"""test rio_tiler.io.zarr.AsyncGroupReader."""

from typing import Any

import attr
import numpy
import pytest
import zarr
from affine import Affine
from rasterio.crs import CRS

from rio_tiler.errors import MissingCRS
from rio_tiler.io.zarr import AsyncGroupReader, GroupReader

from .utils import (
    coordinates_conventions,
    multiscale_conventions,
    proj_conventions,
    spatial_conventions,
)

TIME_SELECTABLE_DIMENSIONS = {
    "time": {"type": "inline", "values": ["2022-01-01T00:00:00Z"]}
}


@pytest.fixture(autouse=True)
def clear_group_metadata_cache():
    """Clear the (shared) group metadata caches between tests.

    MemoryStore cache keys are based on `id()`, which can be reused by a new store.
    """
    AsyncGroupReader.get_group_metadata.cache_clear()
    AsyncGroupReader.list_variables.cache_clear()
    GroupReader.get_group_metadata.cache_clear()
    GroupReader.list_variables.cache_clear()
    yield


@pytest.fixture
def geozarr_store():
    """Create an in-memory GeoZarr store"""
    store = zarr.storage.MemoryStore()

    # Create zarr dataset
    attributes: dict[str, Any] = {}
    attributes["zarr_conventions"] = [
        spatial_conventions,
        proj_conventions,
        multiscale_conventions,
        coordinates_conventions,
    ]
    attributes.update(
        {
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4190000, 510000, 4200000],
            "proj:code": "EPSG:32633",
            "multiscales": {
                "layout": [
                    {
                        "asset": "0",
                        "spatial:dimensions": ["y", "x"],
                        "spatial:shape": [1000, 1000],
                        "spatial:transform": list(
                            Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
                        ),
                    },
                    {
                        "asset": "1",
                        "spatial:dimensions": ["y", "x"],
                        "spatial:shape": [100, 100],
                        "spatial:transform": list(
                            Affine.translation(500000, 4200000) @ Affine.scale(100, -100)
                        ),
                    },
                ]
            },
            "coords:coordinates": {
                "time": {"type": "inline", "values": ["2022-01-01T00:00:00Z"]},
                "y": {"type": "reference", "convention": "spatial"},
                "x": {"type": "reference", "convention": "spatial"},
            },
        }
    )

    # /
    root = zarr.open_group(store, mode="w", zarr_format=3, attributes=attributes)

    # /0
    # Layout 0 - b01 and b02 arrays
    highres_group = root.create_group(
        name="0",
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4190000, 510000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
        },
    )

    arr = numpy.zeros((1, 1000, 1000), dtype="float32") + 1
    arr[:, 0:50, 0:50] = 0

    highres_b01 = highres_group.create_array(
        "b01",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    highres_b01[:] = arr

    highres_b02 = highres_group.create_array(
        "b02",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    highres_b02[:] = arr

    # /1
    # Layout 1 - b02 array only
    arr = numpy.zeros((1, 100, 100), dtype="float32") + 2
    arr[:, 0:5, 0:5] = 0

    lowres_group = root.create_group(
        name="1",
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4190000, 510000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(100, -100)
            ),
        },
    )

    lowres_b02 = lowres_group.create_array(
        "b02",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    lowres_b02[:] = arr

    # Write consolidated metadata
    zarr.consolidate_metadata(root.store)

    return store


@pytest.fixture
def geozarr_root_store():
    """Create an in-memory GeoZarr store without multiscale groups"""
    store = zarr.storage.MemoryStore()

    attributes: dict[str, Any] = {}
    # /
    root = zarr.open_group(store, mode="w", zarr_format=3, attributes=attributes)

    # /data
    group = root.create_group(
        name="data",
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
                coordinates_conventions,
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4190000, 510000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
            "coords:coordinates": {
                "time": {"type": "inline", "values": ["2022-01-01T00:00:00Z"]},
                "y": {"type": "reference", "convention": "spatial"},
                "x": {"type": "reference", "convention": "spatial"},
            },
        },
    )

    arr = numpy.arange(0.0, 1000 * 1000, dtype="float32").reshape(1, 1000, 1000)
    arr[:, 0:50, 0:50] = 0

    b01 = group.create_array(
        "b01",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    b01[:] = arr

    b02 = group.create_array(
        "b02",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    b02[:] = arr

    # Write consolidated metadata
    zarr.consolidate_metadata(root.store)
    return store


@pytest.fixture
def geozarr_root_array_store():
    """Create an in-memory GeoZarr store without groups (only arrays)"""
    store = zarr.storage.MemoryStore()

    attributes = {
        "zarr_conventions": [
            spatial_conventions,
            proj_conventions,
            coordinates_conventions,
        ],
        "spatial:dimensions": ["y", "x"],
        "spatial:bbox": [500000, 4190000, 510000, 4200000],
        "proj:code": "EPSG:32633",
        "spatial:transform": list(
            Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
        ),
        "coords:coordinates": {
            "time": {"type": "inline", "values": ["2022-01-01T00:00:00Z"]},
            "y": {"type": "reference", "convention": "spatial"},
            "x": {"type": "reference", "convention": "spatial"},
        },
    }
    # /
    root = zarr.open_group(store, mode="w", zarr_format=3, attributes=attributes)

    arr = numpy.arange(0.0, 1000 * 1000, dtype="float32").reshape(1, 1000, 1000)
    arr[:, 0:50, 0:50] = 0

    b01 = root.create_array(
        "b01",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    b01[:] = arr

    b02 = root.create_array(
        "b02",
        shape=arr.shape,
        chunks=(1, 64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
        attributes={},
    )
    b02[:] = arr

    # Write consolidated metadata
    zarr.consolidate_metadata(root.store)
    return store


@pytest.mark.asyncio
async def test_geozarr_reader_async(geozarr_store):
    """Test zarr AsyncGroupReader."""
    group = await zarr.api.asynchronous.open_group(store=geozarr_store, mode="r")

    async with AsyncGroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(32633)
        assert geozarrds.bounds == (500000, 4190000, 510000, 4200000)
        assert geozarrds.transform
        assert geozarrds.minzoom == 10
        assert geozarrds.maxzoom == 14

        info = await geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b02",
            },
        ]

        vars = await geozarrds.list_variables()
        assert vars == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b02",
            },
        ]

        # B01 has only one layout to minzoom 14, while b02 has two layouts with minzoom 10 and maxzoom 14
        z = await geozarrds.get_minzoom(variables="b01")
        assert z == 14
        z = await geozarrds.get_maxzoom(variables="b01")
        assert z == 14

        z = await geozarrds.get_minzoom(variables="b02")
        assert z == 10
        z = await geozarrds.get_maxzoom(variables="b02")
        assert z == 14

        meta = await geozarrds.get_group_metadata()
        assert meta["multiscale"]
        assert len(meta["arrays"]["b01"]) == 1
        assert len(meta["arrays"]["b02"]) == 2
        assert meta["arrays"]["b01"][0]["width"] == 1000
        assert meta["arrays"]["b02"][0]["width"] == 1000
        assert meta["arrays"]["b02"][1]["width"] == 100
        assert meta["arrays"]["b01"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }
        assert meta["arrays"]["b02"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        array = meta["arrays"].get("b02")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000
        assert selected["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        selected = geozarrds.select_variable(array, max_size=900)
        assert selected["width"] == 1000

        # GDAL's overview rule: the 10x level is used only when it's at most
        # ~1.2x coarser than the output (nearest) or not coarser (other methods)
        # 1000 / 150 = 6.7 -> 10 >= 6.7 * 1.2 + 0.1
        selected = geozarrds.select_variable(array, max_size=150)
        assert selected["width"] == 1000

        # 1000 / 110 = 9.1 -> 10 < 9.1 * 1.2 + 0.1 (nearest), 10 >= 9.1 + 0.1 (bilinear)
        selected = geozarrds.select_variable(array, max_size=110)
        assert selected["width"] == 100
        selected = geozarrds.select_variable(
            array, max_size=110, resampling_method="bilinear"
        )
        assert selected["width"] == 1000

        selected = geozarrds.select_variable(array, max_size=50)
        assert selected["width"] == 100

        array = meta["arrays"].get("b01")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000

        selected = geozarrds.select_variable(array, max_size=50)
        assert selected["width"] == 1000

        img = await geozarrds.preview(variables=["b01", "b02"])
        assert img.array.shape == (2, 1, 1000, 1000)
        assert img.dimensions == ["variables", "time", "y", "x"]
        assert img.band_descriptions == {
            "variables": ["b01", "b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }
        assert not img.metadata

        img = await geozarrds.preview(
            variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.dimensions == ["variables", "y", "x"]
        assert img.array.shape == (2, 1000, 1000)
        assert img.band_descriptions == ["b01", "b02"]
        assert img.metadata == {"reduced": ["time"]}
        # max-size=1024 so we select the highest resolution (ones)
        assert numpy.ma.unique(img.array[0]).tolist() == [1.0, None]
        assert numpy.ma.unique(img.array[1]).tolist() == [1.0, None]

        img = await geozarrds.preview(
            variables=["b01", "b02"], max_size=100, reduce=[("time", numpy.ma.mean)]
        )
        assert img.band_descriptions == ["b01", "b02"]
        # b01 has only one array (ones)
        assert numpy.ma.unique(img.array[0]).tolist() == [1.0, None]
        # b02 has two arrays (ones: (1000x1000), twos: (100x100))
        assert numpy.ma.unique(img.array[1]).tolist() == [2.0, None]

        stats = await geozarrds.statistics(
            variables=["b01", "b02"], max_size=1024, reduce=[("time", numpy.ma.mean)]
        )
        assert stats["variables1"].description == "b01"
        assert stats["variables1"].min == 1.0
        assert stats["variables1"].max == 1.0
        assert stats["variables2"].description == "b02"
        assert stats["variables2"].min == 1.0
        assert stats["variables2"].max == 1.0

        stats = await geozarrds.statistics(
            variables=["b01", "b02"], max_size=100, reduce=[("time", numpy.ma.mean)]
        )
        assert stats["variables1"].min == 1.0
        assert stats["variables1"].max == 1.0
        assert stats["variables2"].min == 2.0
        assert stats["variables2"].max == 2.0

        pt = await geozarrds.point(
            505000,
            4195000,
            variables=["b01", "b02"],
            coord_crs="EPSG:32633",
        )
        assert pt.array.shape == (2, 1)
        assert pt.dimensions == ["variables", "time"]
        assert pt.band_descriptions == {
            "variables": ["b01", "b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }

        pt = await geozarrds.point(
            505000,
            4195000,
            variables=["b01", "b02"],
            coord_crs="EPSG:32633",
            reduce=[("time", numpy.ma.mean)],
        )
        # select the highest resolution
        assert pt.array.shape == (2,)
        assert pt.data.tolist() == [1.0, 1.0]
        assert pt.band_descriptions == ["b01", "b02"]

        bounds = geozarrds.get_geographic_bounds("epsg:4326")
        center = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
        z10_tile = geozarrds.tms.tile(center[0], center[1], 10)
        z14_tile = geozarrds.tms.tile(center[0], center[1], 14)

        # low res
        img = await geozarrds.tile(
            *z10_tile, variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.statistics()["variables1"].min == 1.0
        assert img.statistics()["variables2"].min == 2.0

        # high res
        img = await geozarrds.tile(
            *z14_tile, variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.statistics()["variables1"].min == 1.0
        assert img.statistics()["variables2"].min == 1.0

        z14_tile = geozarrds.tms.tile(center[0], center[1], 14)
        wgs84_bounds = geozarrds.tms.bounds(z14_tile)

        # PART
        # When no dst_crs is provided, the output should be in the same CRS as the bounds_crs
        img = await geozarrds.part(
            wgs84_bounds,
            variables=["b01", "b02"],
            bounds_crs="EPSG:4326",
            reduce=[("time", numpy.ma.mean)],
        )
        assert img.crs == "EPSG:4326"
        assert img.bounds == wgs84_bounds

        img = await geozarrds.part(
            wgs84_bounds,
            variables=["b01", "b02"],
            bounds_crs="EPSG:4326",
            dst_crs="EPSG:3857",
            reduce=[("time", numpy.ma.mean)],
        )
        assert img.crs == "EPSG:3857"
        assert img.bounds != wgs84_bounds


def test_geozarr_reader(geozarr_store):
    """Test zarr GroupReader."""
    group = zarr.open_group(store=geozarr_store, mode="r")

    with GroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(32633)
        assert geozarrds.bounds == (500000, 4190000, 510000, 4200000)
        assert geozarrds.transform
        assert geozarrds.minzoom == 10
        assert geozarrds.maxzoom == 14

        info = geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b02",
            },
        ]

        vars = geozarrds.list_variables()
        assert vars == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": True,
                "name": "b02",
            },
        ]

        # B01 has only one layout to minzoom 14, while b02 has two layouts with minzoom 10 and maxzoom 14
        z = geozarrds.get_minzoom(variables="b01")
        assert z == 14
        z = geozarrds.get_maxzoom(variables="b01")
        assert z == 14

        z = geozarrds.get_minzoom(variables="b02")
        assert z == 10
        z = geozarrds.get_maxzoom(variables="b02")
        assert z == 14

        meta = geozarrds.get_group_metadata()
        assert meta["multiscale"]
        assert len(meta["arrays"]["b01"]) == 1
        assert len(meta["arrays"]["b02"]) == 2
        assert meta["arrays"]["b01"][0]["width"] == 1000
        assert meta["arrays"]["b02"][0]["width"] == 1000
        assert meta["arrays"]["b02"][1]["width"] == 100
        assert meta["arrays"]["b01"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }
        assert meta["arrays"]["b02"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        array = meta["arrays"].get("b02")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000
        assert selected["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        selected = geozarrds.select_variable(array, max_size=900)
        assert selected["width"] == 1000

        # GDAL's overview rule: the 10x level is used only when it's at most
        # ~1.2x coarser than the output (nearest) or not coarser (other methods)
        # 1000 / 150 = 6.7 -> 10 >= 6.7 * 1.2 + 0.1
        selected = geozarrds.select_variable(array, max_size=150)
        assert selected["width"] == 1000

        # 1000 / 110 = 9.1 -> 10 < 9.1 * 1.2 + 0.1 (nearest), 10 >= 9.1 + 0.1 (bilinear)
        selected = geozarrds.select_variable(array, max_size=110)
        assert selected["width"] == 100
        selected = geozarrds.select_variable(
            array, max_size=110, resampling_method="bilinear"
        )
        assert selected["width"] == 1000

        selected = geozarrds.select_variable(array, max_size=50)
        assert selected["width"] == 100

        array = meta["arrays"].get("b01")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000

        selected = geozarrds.select_variable(array, max_size=50)
        assert selected["width"] == 1000

        img = geozarrds.preview(variables=["b01", "b02"])
        assert img.array.shape == (2, 1, 1000, 1000)
        assert img.dimensions == ["variables", "time", "y", "x"]
        assert img.band_descriptions == {
            "variables": ["b01", "b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }
        assert not img.metadata

        img = geozarrds.preview(
            variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.dimensions == ["variables", "y", "x"]
        assert img.array.shape == (2, 1000, 1000)
        assert img.band_descriptions == ["b01", "b02"]
        assert img.metadata == {"reduced": ["time"]}
        # max-size=1024 so we select the highest resolution (ones)
        assert numpy.ma.unique(img.array[0]).tolist() == [1.0, None]
        assert numpy.ma.unique(img.array[1]).tolist() == [1.0, None]

        img = geozarrds.preview(
            variables=["b01", "b02"], max_size=100, reduce=[("time", numpy.ma.mean)]
        )
        assert img.band_descriptions == ["b01", "b02"]
        # b01 has only one array (ones)
        assert numpy.ma.unique(img.array[0]).tolist() == [1.0, None]
        # b02 has two arrays (ones: (1000x1000), twos: (100x100))
        assert numpy.ma.unique(img.array[1]).tolist() == [2.0, None]

        stats = geozarrds.statistics(
            variables=["b01", "b02"], max_size=1024, reduce=[("time", numpy.ma.mean)]
        )
        assert stats["variables1"].min == 1.0
        assert stats["variables1"].max == 1.0
        assert stats["variables2"].min == 1.0
        assert stats["variables2"].max == 1.0

        stats = geozarrds.statistics(
            variables=["b01", "b02"], max_size=100, reduce=[("time", numpy.ma.mean)]
        )
        assert stats["variables1"].min == 1.0
        assert stats["variables1"].max == 1.0
        assert stats["variables2"].min == 2.0
        assert stats["variables2"].max == 2.0

        pt = geozarrds.point(
            505000,
            4195000,
            variables=["b01", "b02"],
            coord_crs="EPSG:32633",
        )
        assert pt.array.shape == (2, 1)
        assert pt.dimensions == ["variables", "time"]
        assert pt.band_descriptions == {
            "variables": ["b01", "b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }

        pt = geozarrds.point(
            505000,
            4195000,
            variables=["b01", "b02"],
            coord_crs="EPSG:32633",
            reduce=[("time", numpy.ma.mean)],
        )
        # select the highest resolution
        assert pt.array.shape == (2,)
        assert pt.data.tolist() == [1.0, 1.0]
        assert pt.band_descriptions == ["b01", "b02"]

        bounds = geozarrds.get_geographic_bounds("epsg:4326")
        center = ((bounds[0] + bounds[2]) / 2, (bounds[1] + bounds[3]) / 2)
        z10_tile = geozarrds.tms.tile(center[0], center[1], 10)
        z14_tile = geozarrds.tms.tile(center[0], center[1], 14)

        # low res
        img = geozarrds.tile(
            *z10_tile, variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.statistics()["variables1"].min == 1.0
        assert img.statistics()["variables2"].min == 2.0

        # high res
        img = geozarrds.tile(
            *z14_tile, variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.statistics()["variables1"].min == 1.0
        assert img.statistics()["variables2"].min == 1.0

        z14_tile = geozarrds.tms.tile(center[0], center[1], 14)
        wgs84_bounds = geozarrds.tms.bounds(z14_tile)

        # PART
        # When no dst_crs is provided, the output should be in the same CRS as the bounds_crs
        img = geozarrds.part(
            wgs84_bounds,
            variables=["b01", "b02"],
            bounds_crs="EPSG:4326",
            reduce=[("time", numpy.ma.mean)],
        )
        assert img.crs == "EPSG:4326"
        assert img.bounds == wgs84_bounds

        img = geozarrds.part(
            wgs84_bounds,
            variables=["b01", "b02"],
            bounds_crs="EPSG:4326",
            dst_crs="EPSG:3857",
            reduce=[("time", numpy.ma.mean)],
        )
        assert img.crs == "EPSG:3857"
        assert img.bounds != wgs84_bounds


@pytest.mark.asyncio
async def test_geozarr_root_async(geozarr_root_store):
    """Test AsyncGroupReader

    - root zarr store without any attribute:
        - bounds should be (-180, -90, 180, 90)
        - CRS should be EPSG:4326
        - minzoom should be 0 (TMS)
        - maxzoom should be 24 (TMS)

    """
    group = await zarr.api.asynchronous.open_group(store=geozarr_root_store, mode="r")

    async with AsyncGroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(4326)
        assert geozarrds.bounds == (-180, -90, 180, 90)
        assert not geozarrds.transform
        assert geozarrds.minzoom == 0
        assert geozarrds.maxzoom == 24

        info = await geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": "data",
                "long_name": "data:b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": "data",
                "long_name": "data:b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        vars = await geozarrds.list_variables()
        assert vars == [
            {
                "group": "data",
                "long_name": "data:b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": "data",
                "long_name": "data:b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        # No arrays/metadata at root level
        meta = await geozarrds.get_group_metadata()
        assert meta == {
            "crs": None,
            "bbox": None,
            "transform": None,
            "multiscale": False,
            "arrays": {},
            "invalid_arrays": 0,
        }

        meta = await geozarrds.get_group_metadata("data")
        assert meta["crs"] == CRS.from_epsg(32633)
        assert meta["bbox"] == [500000, 4190000, 510000, 4200000]
        assert len(meta["arrays"]["b01"]) == 1
        assert len(meta["arrays"]["b02"]) == 1
        assert meta["arrays"]["b01"][0]["width"] == 1000
        assert meta["arrays"]["b02"][0]["width"] == 1000
        assert meta["arrays"]["b01"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }
        assert meta["arrays"]["b02"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        # No Multiscale
        z = await geozarrds.get_minzoom(variables="data:b01")
        assert z == 14
        z = await geozarrds.get_maxzoom(variables="data:b01")
        assert z == 14

        array = meta["arrays"].get("b01")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000
        assert selected["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        bbox = await geozarrds.get_bounds(variables="data:b01")
        assert bbox == (
            14.999999999999982,
            37.857404200399316,
            15.113817624024337,
            37.94758957178317,
        )

        bbox = await geozarrds.get_bounds(variables="data:b01", crs=CRS.from_epsg(32633))
        assert bbox == (500000, 4190000, 510000, 4200000)

        img = await geozarrds.preview(variables=["data:b01", "data:b02"])
        assert img.dimensions == ["variables", "time", "y", "x"]
        assert img.band_descriptions == {
            "variables": ["data:b01", "data:b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }

        img = await geozarrds.preview(
            variables=["data:b01", "data:b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_descriptions == ["data:b01", "data:b02"]


def test_geozarr_root(geozarr_root_store):
    """Test AsyncGroupReader

    - root zarr store without any attribute:
        - bounds should be (-180, -90, 180, 90)
        - CRS should be EPSG:4326
        - minzoom should be 0 (TMS)
        - maxzoom should be 24 (TMS)

    """
    group = zarr.open_group(store=geozarr_root_store, mode="r")

    with GroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(4326)
        assert geozarrds.bounds == (-180, -90, 180, 90)
        assert not geozarrds.transform
        assert geozarrds.minzoom == 0
        assert geozarrds.maxzoom == 24

        info = geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": "data",
                "long_name": "data:b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": "data",
                "long_name": "data:b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        vars = geozarrds.list_variables()
        assert vars == [
            {
                "group": "data",
                "long_name": "data:b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": "data",
                "long_name": "data:b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        # No arrays/metadata at root level
        meta = geozarrds.get_group_metadata()
        assert meta == {
            "crs": None,
            "bbox": None,
            "transform": None,
            "multiscale": False,
            "arrays": {},
            "invalid_arrays": 0,
        }

        meta = geozarrds.get_group_metadata("data")
        assert meta["crs"] == CRS.from_epsg(32633)
        assert meta["bbox"] == [500000, 4190000, 510000, 4200000]
        assert len(meta["arrays"]["b01"]) == 1
        assert len(meta["arrays"]["b02"]) == 1
        assert meta["arrays"]["b01"][0]["width"] == 1000
        assert meta["arrays"]["b02"][0]["width"] == 1000
        assert meta["arrays"]["b01"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }
        assert meta["arrays"]["b02"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        # No Multiscale
        z = geozarrds.get_minzoom(variables="data:b01")
        assert z == 14
        z = geozarrds.get_maxzoom(variables="data:b01")
        assert z == 14

        array = meta["arrays"].get("b01")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000
        assert selected["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        bbox = geozarrds.get_bounds(variables="data:b01")
        assert bbox == (
            14.999999999999982,
            37.857404200399316,
            15.113817624024337,
            37.94758957178317,
        )

        bbox = geozarrds.get_bounds(variables="data:b01", crs=CRS.from_epsg(32633))
        assert bbox == (500000, 4190000, 510000, 4200000)

        img = geozarrds.preview(variables=["data:b01", "data:b02"])
        assert img.dimensions == ["variables", "time", "y", "x"]
        assert img.band_descriptions == {
            "variables": ["data:b01", "data:b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }

        img = geozarrds.preview(
            variables=["data:b01", "data:b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_descriptions == ["data:b01", "data:b02"]


@pytest.mark.asyncio
async def test_geozarr_root_with_arrays_async(geozarr_root_array_store):
    """Test AsyncGroupReader"""
    group = await zarr.api.asynchronous.open_group(
        store=geozarr_root_array_store, mode="r"
    )

    async with AsyncGroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(32633)
        assert geozarrds.bounds == (500000, 4190000, 510000, 4200000)
        assert geozarrds.transform
        assert geozarrds.minzoom == 14
        assert geozarrds.maxzoom == 14

        info = await geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        vars = await geozarrds.list_variables()
        assert vars == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        meta = await geozarrds.get_group_metadata()
        assert meta["crs"] == CRS.from_epsg(32633)
        assert meta["bbox"] == [500000, 4190000, 510000, 4200000]
        assert len(meta["arrays"]["b01"]) == 1
        assert len(meta["arrays"]["b02"]) == 1
        assert meta["arrays"]["b01"][0]["width"] == 1000
        assert meta["arrays"]["b02"][0]["width"] == 1000
        assert meta["arrays"]["b01"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }
        assert meta["arrays"]["b02"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        # No Multiscale
        z = await geozarrds.get_minzoom(variables="b01")
        assert z == 14
        z = await geozarrds.get_maxzoom(variables="b01")
        assert z == 14

        array = meta["arrays"].get("b01")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000
        assert selected["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        bbox = await geozarrds.get_bounds(variables="b01")
        assert bbox == (
            14.999999999999982,
            37.857404200399316,
            15.113817624024337,
            37.94758957178317,
        )

        bbox = await geozarrds.get_bounds(variables="b01", crs=CRS.from_epsg(32633))
        assert bbox == (500000, 4190000, 510000, 4200000)

        img = await geozarrds.preview(variables=["b01", "b02"])
        assert img.array.shape == (2, 1, 1000, 1000)
        assert img.dimensions == ["variables", "time", "y", "x"]
        assert img.band_descriptions == {
            "variables": ["b01", "b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }

        img = await geozarrds.preview(
            variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.array.shape == (2, 1000, 1000)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_descriptions == ["b01", "b02"]


def test_geozarr_root_with_arrays(geozarr_root_array_store):
    """Test GroupReader"""
    group = zarr.open_group(store=geozarr_root_array_store, mode="r")

    with GroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(32633)
        assert geozarrds.bounds == (500000, 4190000, 510000, 4200000)
        assert geozarrds.transform
        assert geozarrds.minzoom == 14
        assert geozarrds.maxzoom == 14

        info = geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        vars = geozarrds.list_variables()
        assert vars == [
            {
                "group": None,
                "long_name": "b01",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": None,
                "long_name": "b02",
                "dimensions": ("time", "y", "x"),
                "selectable_dimensions": TIME_SELECTABLE_DIMENSIONS,
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        meta = geozarrds.get_group_metadata()
        assert meta["crs"] == CRS.from_epsg(32633)
        assert meta["bbox"] == [500000, 4190000, 510000, 4200000]
        assert len(meta["arrays"]["b01"]) == 1
        assert len(meta["arrays"]["b02"]) == 1
        assert meta["arrays"]["b01"][0]["width"] == 1000
        assert meta["arrays"]["b02"][0]["width"] == 1000
        assert meta["arrays"]["b01"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }
        assert meta["arrays"]["b02"][0]["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        # No Multiscale
        z = geozarrds.get_minzoom(variables="b01")
        assert z == 14
        z = geozarrds.get_maxzoom(variables="b01")
        assert z == 14

        array = meta["arrays"].get("b01")
        selected = geozarrds.select_variable(array)
        assert selected["width"] == 1000
        assert selected["coordinates"]["time"] == {
            "type": "inline",
            "values": ["2022-01-01T00:00:00Z"],
        }

        bbox = geozarrds.get_bounds(variables="b01")
        assert bbox == (
            14.999999999999982,
            37.857404200399316,
            15.113817624024337,
            37.94758957178317,
        )

        bbox = geozarrds.get_bounds(variables="b01", crs=CRS.from_epsg(32633))
        assert bbox == (500000, 4190000, 510000, 4200000)

        img = geozarrds.preview(variables=["b01", "b02"])
        assert img.array.shape == (2, 1, 1000, 1000)
        assert img.dimensions == ["variables", "time", "y", "x"]
        assert img.band_descriptions == {
            "variables": ["b01", "b02"],
            "time": ["2022-01-01T00:00:00Z"],
        }

        img = geozarrds.preview(
            variables=["b01", "b02"], reduce=[("time", numpy.ma.mean)]
        )
        assert img.array.shape == (2, 1000, 1000)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_descriptions == ["b01", "b02"]


@pytest.mark.asyncio
async def test_custom_geozarr_separator_async():
    """Test Custom AsyncGroupReader"""

    @attr.s
    class CAsyncGroupReader(AsyncGroupReader):
        """Custom AsyncGroupReader with custom group/variable separator."""

        _group_var_sep: str = "::"

    store = zarr.storage.MemoryStore()

    attributes: dict[str, Any] = {}
    # /
    root = zarr.open_group(store, mode="w", zarr_format=3, attributes=attributes)

    # /data
    group = root.create_group(
        name="data",
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4190000, 510000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
        },
    )

    arr = numpy.arange(0.0, 1000 * 1000, dtype="float32").reshape(1000, 1000)
    arr[0:50, 0:50] = 0

    b01 = group.create_array(
        "b01",
        shape=arr.shape,
        chunks=(64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["y", "x"],
        attributes={},
    )
    b01[:] = arr

    b02 = group.create_array(
        "b02",
        shape=arr.shape,
        chunks=(64, 64),
        dtype="float32",
        fill_value=0,
        dimension_names=["y", "x"],
        attributes={},
    )
    b02[:] = arr

    # Write consolidated metadata
    zarr.consolidate_metadata(root.store)

    ###########################################################################
    group = await zarr.api.asynchronous.open_group(store=store, mode="r")

    async with CAsyncGroupReader(input=group) as geozarrds:
        assert geozarrds.crs == CRS.from_epsg(4326)
        assert geozarrds.bounds == (-180, -90, 180, 90)
        assert not geozarrds.transform
        assert geozarrds._minzoom == 0
        assert await geozarrds.get_minzoom() == 0
        assert geozarrds._maxzoom == 24
        assert await geozarrds.get_maxzoom() == 24

        info = await geozarrds.info()
        assert info.driver == "GeoZarr"
        assert info.variables == [
            {
                "group": "data",
                "long_name": "data::b01",
                "dimensions": ("y", "x"),
                "selectable_dimensions": {},
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b01",
            },
            {
                "group": "data",
                "long_name": "data::b02",
                "dimensions": ("y", "x"),
                "selectable_dimensions": {},
                "dtype": "float32",
                "valid_min": None,
                "valid_max": None,
                "multiscale": False,
                "name": "b02",
            },
        ]

        # No arrays/metadata at root level
        meta = await geozarrds.get_group_metadata()
        assert meta == {
            "crs": None,
            "bbox": None,
            "transform": None,
            "multiscale": False,
            "arrays": {},
            "invalid_arrays": 0,
        }

        # No Multiscale
        z = await geozarrds.get_minzoom(variables="data::b01")
        assert z == 14


TIMES = ["2025-01-01T00:00:00Z", "2025-02-01T00:00:00Z"]


@pytest.fixture
def geozarr_4d_store():
    """Create an in-memory GeoZarr store with 4D (time, z, y, x) arrays."""
    store = zarr.storage.MemoryStore()
    root = zarr.open_group(store, mode="w", zarr_format=3)

    group = root.create_group(
        name="data",
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
                coordinates_conventions,
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4199000, 501000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
            "coords:coordinates": {
                "time": {"type": "inline", "values": TIMES},
                "z": {"type": "inline", "values": [0, 10, 20]},
                "y": {"type": "reference", "convention": "spatial"},
                "x": {"type": "reference", "convention": "spatial"},
            },
        },
    )

    # value = offset + time * 10 + z
    data = (
        numpy.arange(2)[:, None, None, None] * 10
        + numpy.arange(3)[None, :, None, None]
        + numpy.zeros((2, 3, 100, 100))
    ).astype("float32")
    for name, offset in [("a", 100), ("b", 200)]:
        arr = group.create_array(
            name,
            shape=data.shape,
            chunks=(1, 1, 50, 50),
            dtype="float32",
            fill_value=-1,
            dimension_names=["time", "z", "y", "x"],
        )
        arr[:] = data + offset

    return store


def test_group_reader_sel(geozarr_4d_store):
    """Test sel forwarded to the arrays."""
    with GroupReader(input=zarr.open_group(geozarr_4d_store, mode="r")) as src:
        # only non-spatial coordinates
        for var in src.list_variables():
            assert var["selectable_dimensions"] == {
                "time": {"type": "inline", "values": TIMES},
                "z": {"type": "inline", "values": [0, 10, 20]},
            }

        # Scalar selection on all the dimensions: one band per variable (2D)
        # 2D variables are stacked directly on the `variables` dimension
        img = src.preview(
            variables=["data:a", "data:b"],
            sel=[
                {"dimension": "time", "values": TIMES[1]},
                {"dimension": "z", "values": 10},
            ],
        )
        assert img.array.shape == (2, 100, 100)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_names == ["variables1", "variables2"]
        assert img.band_descriptions == ["data:a", "data:b"]
        assert img.array[:, 0, 0].tolist() == [111, 211]

        img = src.preview(
            variables=["data:a", "data:b"],
            sel=[
                {"dimension": "time", "values": "2025-01-20", "method": "nearest"},
                {"dimension": "z", "values": 12, "method": "nearest"},
            ],
            expression="variables2-variables1",
        )
        assert img.array[0, 0, 0] == 100

        # 3D output for one variable
        img = src.part(
            (500000, 4199500, 500500, 4200000),
            bounds_crs=CRS.from_epsg(32633),
            variables="data:a",
            sel=[{"dimension": "time", "values": TIMES[0]}],
        )
        # single variable is not stacked
        assert img.array.shape == (3, 50, 50)
        assert img.dimensions == ["z", "y", "x"]
        assert img.band_descriptions == ["0", "10", "20"]
        assert img.array[:, 0, 0].tolist() == [100, 101, 102]

        img = src.tile(
            # center of the dataset (EPSG:32633 500250, 4199750)
            *src.tms.tile(15.0028, 37.9453, 15),
            variables="data:a",
            sel=[{"dimension": "z", "values": 0}],
        )
        assert img.array.shape == (2, 256, 256)
        assert img.dimensions == ["time", "y", "x"]

        pt = src.point(
            500005,
            4199995,
            coord_crs=CRS.from_epsg(32633),
            variables=["data:a", "data:b"],
            sel=[
                {"dimension": "time", "values": TIMES[0]},
                {"dimension": "z", "values": 20},
            ],
        )
        assert pt.dimensions == ["variables"]
        assert pt.band_descriptions == ["data:a", "data:b"]
        assert pt.array.tolist() == [102, 202]

        stats = src.statistics(
            variables="data:a",
            sel=[
                {"dimension": "time", "values": TIMES[1]},
                {"dimension": "z", "values": 0},
            ],
        )
        assert stats["b1"].min == 110

        # N-D output for one variable
        img = src.preview(variables="data:a")
        assert img.array.shape == (2, 3, 100, 100)
        assert img.dimensions == ["time", "z", "y", "x"]
        assert img.band_names == {"time": ["time1", "time2"], "z": ["z1", "z2", "z3"]}
        assert img.band_descriptions == {"time": TIMES, "z": ["0", "10", "20"]}

        pt = src.point(
            500005, 4199995, coord_crs=CRS.from_epsg(32633), variables="data:a"
        )
        assert pt.array.shape == (2, 3)
        assert pt.dimensions == ["time", "z"]

        # N-D output for multiple variables
        img = src.preview(variables=["data:a", "data:b"])
        assert img.array.shape == (2, 2, 3, 100, 100)
        assert img.dimensions == ["variables", "time", "z", "y", "x"]

        img = src.preview(
            variables=["data:a", "data:b"],
            reduce=[("time", numpy.ma.mean), ("z", numpy.ma.max)],
        )
        assert img.array.shape == (2, 100, 100)
        assert img.dimensions == ["variables", "y", "x"]
        # mean(time) = 5 and max(z) = 2
        assert img.array[:, 0, 0].tolist() == [107, 207]

        # Per-variable selection
        img = src.preview(
            variables=[
                {
                    "name": "data:a",
                    "sel": [
                        {"dimension": "time", "values": TIMES[0]},
                        {"dimension": "z", "values": 10},
                    ],
                },
                {
                    "name": "data:b",
                    "sel": [
                        {"dimension": "time", "values": TIMES[1]},
                        {"dimension": "z", "values": 10},
                    ],
                },
            ],
        )
        assert img.array.shape == (2, 100, 100)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_names == ["variables1", "variables2"]
        assert img.band_descriptions == ["data:a", "data:b"]
        assert img.array[:, 0, 0].tolist() == [101, 211]

        # Mixed
        img = src.preview(
            variables=[
                {
                    "name": "data:a",
                    "sel": [
                        {"dimension": "time", "values": TIMES[0]},
                        {"dimension": "z", "values": 10},
                    ],
                },
                "data:b",
            ],
            sel=[
                {"dimension": "time", "values": TIMES[1]},
                {"dimension": "z", "values": 10},
            ],
        )
        assert img.array.shape == (2, 100, 100)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_names == ["variables1", "variables2"]
        assert img.band_descriptions == ["data:a", "data:b"]
        assert img.array[:, 0, 0].tolist() == [101, 211]


@pytest.mark.asyncio
async def test_async_group_reader_sel(geozarr_4d_store):
    """Test sel forwarded to the arrays."""
    group = await zarr.api.asynchronous.open_group(store=geozarr_4d_store, mode="r")
    async with AsyncGroupReader(input=group) as src:
        img = await src.preview(
            variables=["data:a", "data:b"],
            sel=[
                {"dimension": "time", "values": TIMES[1]},
                {"dimension": "z", "values": 10},
            ],
        )
        assert img.array[:, 0, 0].tolist() == [111, 211]
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_names == ["variables1", "variables2"]
        assert img.band_descriptions == ["data:a", "data:b"]

        img = await src.feature(
            {
                "type": "Polygon",
                "coordinates": [
                    [
                        [500000, 4199500],
                        [500500, 4199500],
                        [500500, 4200000],
                        [500000, 4200000],
                        [500000, 4199500],
                    ]
                ],
            },
            shape_crs=CRS.from_epsg(32633),
            variables="data:a",
            sel=[{"dimension": "z", "values": [0, 20]}],
        )
        assert img.array.shape == (2, 2, 50, 50)
        assert img.band_descriptions == {"time": TIMES, "z": ["0", "20"]}

        pt = await src.point(
            500005,
            4199995,
            coord_crs=CRS.from_epsg(32633),
            variables="data:b",
            sel=[{"dimension": "z", "values": 0}],
        )
        assert pt.dimensions == ["time"]
        assert pt.band_descriptions == TIMES
        assert pt.array.tolist() == [200, 210]

        pt = await src.point(
            500005,
            4199995,
            coord_crs=CRS.from_epsg(32633),
            variables="data:b",
            sel=[{"dimension": "z", "values": 0}],
            reduce=[("time", numpy.ma.mean)],
        )
        assert pt.dimensions == ["time"]
        assert pt.array.tolist() == [205]

        # Per-variable selection
        img = await src.preview(
            variables=[
                {
                    "name": "data:a",
                    "sel": [
                        {"dimension": "time", "values": TIMES[0]},
                        {"dimension": "z", "values": 10},
                    ],
                },
                {
                    "name": "data:b",
                    "sel": [
                        {"dimension": "time", "values": TIMES[1]},
                        {"dimension": "z", "values": 10},
                    ],
                },
            ],
        )
        assert img.array.shape == (2, 100, 100)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_names == ["variables1", "variables2"]
        assert img.band_descriptions == ["data:a", "data:b"]
        assert img.array[:, 0, 0].tolist() == [101, 211]

        # Mixed
        img = await src.preview(
            variables=[
                {
                    "name": "data:a",
                    "sel": [
                        {"dimension": "time", "values": TIMES[0]},
                        {"dimension": "z", "values": 10},
                    ],
                },
                "data:b",
            ],
            sel=[
                {"dimension": "time", "values": TIMES[1]},
                {"dimension": "z", "values": 10},
            ],
        )
        assert img.array.shape == (2, 100, 100)
        assert img.dimensions == ["variables", "y", "x"]
        assert img.band_names == ["variables1", "variables2"]
        assert img.band_descriptions == ["data:a", "data:b"]
        assert img.array[:, 0, 0].tolist() == [101, 211]


@pytest.fixture
def geozarr_no_coords_store():
    """Create an in-memory GeoZarr store without coordinates."""
    store = zarr.storage.MemoryStore()
    root = zarr.open_group(store, mode="w", zarr_format=3)

    group = root.create_group(
        name="data",
        attributes={
            "zarr_conventions": [spatial_conventions, proj_conventions],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4199000, 501000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
        },
    )

    # No coordinates
    arr = group.create_array(
        "a",
        shape=(10, 100, 100),
        chunks=(1, 50, 50),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "y", "x"],
    )
    arr[:] = numpy.ones((10, 100, 100), dtype="float32")

    # No coordinates (4D)
    arr = group.create_array(
        "b",
        shape=(2, 3, 100, 100),
        chunks=(1, 1, 50, 50),
        dtype="float32",
        fill_value=0,
        dimension_names=["time", "z", "y", "x"],
    )
    arr[:] = numpy.ones((2, 3, 100, 100), dtype="float32")

    return store


NO_COORDS_EXPECTED = {
    "a": {"time": {"type": "interval", "start": 0, "end": 9, "step": 1}},
    "b": {
        "time": {"type": "interval", "start": 0, "end": 1, "step": 1},
        "z": {"type": "interval", "start": 0, "end": 2, "step": 1},
    },
}


def test_group_reader_default_coordinates(geozarr_no_coords_store):
    """Test default coordinates for non-spatial dimensions."""
    with GroupReader(input=zarr.open_group(geozarr_no_coords_store, mode="r")) as src:
        variables = src.list_variables()
        assert {
            v["name"]: v["selectable_dimensions"] for v in variables
        } == NO_COORDS_EXPECTED


@pytest.mark.asyncio
async def test_async_group_reader_default_coordinates(geozarr_no_coords_store):
    """Test default coordinates for non-spatial dimensions."""
    group = await zarr.api.asynchronous.open_group(
        store=geozarr_no_coords_store, mode="r"
    )
    async with AsyncGroupReader(input=group) as src:
        variables = await src.list_variables()
        assert {
            v["name"]: v["selectable_dimensions"] for v in variables
        } == NO_COORDS_EXPECTED


@pytest.fixture
def geozarr_array_coords_store():
    """Create an in-memory GeoZarr store with `array` coordinates."""
    store = zarr.storage.MemoryStore()
    root = zarr.open_group(store, mode="w", zarr_format=3)

    group = root.create_group(
        name="data",
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
                coordinates_conventions,
            ],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4199000, 501000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
            # NOTE: path relative to the group
            "coords:coordinates": {"time": {"type": "array", "path": "time"}},
        },
    )

    time = group.create_array("time", shape=(2,), dtype="datetime64[ns]")
    time[:] = numpy.array(["2022-01-01", "2022-02-01"], dtype="datetime64[ns]")

    # value = time position
    data = numpy.arange(2)[:, None, None] * numpy.ones((2, 100, 100))

    # `a` uses the group coordinates
    arr = group.create_array(
        "a",
        shape=(2, 100, 100),
        chunks=(1, 50, 50),
        dtype="float32",
        dimension_names=["time", "y", "x"],
    )
    arr[:] = data

    # `b` declares its own coordinates (path relative to the array)
    arr = group.create_array(
        "b",
        shape=(2, 100, 100),
        chunks=(1, 50, 50),
        dtype="float32",
        dimension_names=["time", "y", "x"],
        attributes={
            "zarr_conventions": [coordinates_conventions],
            "coords:coordinates": {"time": {"type": "array", "path": "../time"}},
        },
    )
    arr[:] = data + 10

    return store


ARRAY_COORDS_TIMES = ["2022-01-01T00:00:00Z", "2022-02-01T00:00:00Z"]
ARRAY_COORDS_EXPECTED = {
    "a": {"time": {"type": "array", "path": "/data/time"}},
    "b": {"time": {"type": "array", "path": "../time"}},
}


def test_group_reader_array_coordinates(geozarr_array_coords_store):
    """Test `array` coordinates declared at group and array level."""
    with GroupReader(input=zarr.open_group(geozarr_array_coords_store, mode="r")) as src:
        variables = src.list_variables()
        assert {
            v["name"]: v["selectable_dimensions"] for v in variables
        } == ARRAY_COORDS_EXPECTED

        img = src.preview(variables="data:a")
        assert img.band_descriptions == ARRAY_COORDS_TIMES

        img = src.preview(
            variables=["data:a", "data:b"],
            sel=[{"dimension": "time", "values": "2022-01-25", "method": "nearest"}],
        )
        assert img.array[:, 0, 0].tolist() == [1, 11]


@pytest.mark.asyncio
async def test_async_group_reader_array_coordinates(geozarr_array_coords_store):
    """Test `array` coordinates declared at group and array level (async)."""
    group = await zarr.api.asynchronous.open_group(
        store=geozarr_array_coords_store, mode="r"
    )
    async with AsyncGroupReader(input=group) as src:
        variables = await src.list_variables()
        assert {
            v["name"]: v["selectable_dimensions"] for v in variables
        } == ARRAY_COORDS_EXPECTED

        img = await src.preview(variables="data:a")
        assert img.band_descriptions == ARRAY_COORDS_TIMES

        img = await src.preview(
            variables=["data:a", "data:b"],
            sel=[{"dimension": "time", "values": "2022-01-25", "method": "nearest"}],
        )
        assert img.array[:, 0, 0].tolist() == [1, 11]


@pytest.fixture
def geozarr_root_footprint_store():
    """Root group with only a footprint: `spatial:bbox` and a CRS, no `spatial:dimensions`.

    The `spatial` convention requires `spatial:dimensions` on arrays only, so a group
    can declare the convention with a bounding box alone (e.g. the store root of the
    EOPF Explorer GeoZarr products).
    """
    store = zarr.storage.MemoryStore()
    root = zarr.open_group(
        store,
        mode="w",
        zarr_format=3,
        attributes={
            "zarr_conventions": [spatial_conventions, proj_conventions],
            "spatial:bbox": [14.99, 37.92, 15.01, 37.93],
            "proj:code": "EPSG:4326",
        },
    )
    group = root.create_group(
        name="data",
        attributes={
            "zarr_conventions": [spatial_conventions, proj_conventions],
            "spatial:dimensions": ["y", "x"],
            "spatial:bbox": [500000, 4199000, 501000, 4200000],
            "proj:code": "EPSG:32633",
            "spatial:transform": list(
                Affine.translation(500000, 4200000) @ Affine.scale(10, -10)
            ),
        },
    )
    arr = group.create_array(
        "a",
        shape=(100, 100),
        chunks=(50, 50),
        dtype="float32",
        fill_value=0,
        dimension_names=["y", "x"],
    )
    arr[:] = numpy.ones((100, 100), dtype="float32")

    return store


def test_group_reader_root_without_spatial_dimensions(geozarr_root_footprint_store):
    """A group with the `spatial` convention but no `spatial:dimensions` can be read."""
    with GroupReader(
        input=zarr.open_group(geozarr_root_footprint_store, mode="r")
    ) as src:
        assert src.get_group_metadata()["arrays"] == {}
        assert [v["long_name"] for v in src.list_variables()] == ["data:a"]

        img = src.part(
            (500100, 4199100, 500900, 4199900),
            dst_crs="EPSG:32633",
            bounds_crs="EPSG:32633",
            variables=["/data:a"],
        )
        assert img.array.shape == (1, 80, 80)
        assert not img.array.mask.any()


@pytest.mark.asyncio
async def test_async_group_reader_root_without_spatial_dimensions(
    geozarr_root_footprint_store,
):
    """A group with the `spatial` convention but no `spatial:dimensions` can be read."""
    group = await zarr.api.asynchronous.open_group(
        store=geozarr_root_footprint_store, mode="r"
    )
    async with AsyncGroupReader(input=group) as src:
        assert (await src.get_group_metadata())["arrays"] == {}
        assert [v["long_name"] for v in await src.list_variables()] == ["data:a"]

        img = await src.part(
            (500100, 4199100, 500900, 4199900),
            dst_crs="EPSG:32633",
            bounds_crs="EPSG:32633",
            variables=["/data:a"],
        )
        assert img.array.shape == (1, 80, 80)
        assert not img.array.mask.any()


def _create_multiscale_store(
    root_attributes: dict[str, Any],
    level_proj: bool = True,
    reverse: bool = False,
) -> zarr.storage.MemoryStore:
    """Create a 2 levels multiscale store, `spatial:transform` only set in the layout."""
    store = zarr.storage.MemoryStore()

    levels = [
        ("0", 100, Affine.translation(500000, 4200000) @ Affine.scale(10, -10)),
        ("1", 10, Affine.translation(500000, 4200000) @ Affine.scale(100, -100)),
    ]
    if reverse:
        levels = levels[::-1]

    attributes: dict[str, Any] = {
        "zarr_conventions": [
            spatial_conventions,
            multiscale_conventions,
            *([proj_conventions] if "proj:code" in root_attributes else []),
        ],
        "spatial:dimensions": ["y", "x"],
        "multiscales": {
            "layout": [
                {
                    "asset": name,
                    "spatial:shape": [size, size],
                    "spatial:transform": list(transform)[:6],
                }
                for name, size, transform in levels
            ]
        },
        **root_attributes,
    }
    root = zarr.open_group(store, mode="w", zarr_format=3, attributes=attributes)

    for name, size, _ in levels:
        level_attributes: dict[str, Any] = {
            "zarr_conventions": [spatial_conventions],
            "spatial:dimensions": ["y", "x"],
        }
        if level_proj:
            level_attributes["zarr_conventions"].append(proj_conventions)
            level_attributes["proj:code"] = "EPSG:32633"

        level = root.create_group(name=name, attributes=level_attributes)
        arr = level.create_array(
            "data",
            shape=(size, size),
            dtype="float32",
            fill_value=0,
            dimension_names=["y", "x"],
        )
        arr[:] = numpy.ones((size, size), dtype="float32")

    return store


def test_group_reader_multiscale_level_proj():
    """`proj` declared only on the multiscale level groups (direct parents of the arrays)."""
    store = _create_multiscale_store({}, level_proj=True)
    with GroupReader(input=zarr.open_group(store, mode="r")) as src:
        arrays = src.get_group_metadata()["arrays"]
        assert len(arrays["data"]) == 2
        assert all(a["crs"] == CRS.from_epsg(32633) for a in arrays["data"])

    # No CRS anywhere
    GroupReader.get_group_metadata.cache_clear()
    store = _create_multiscale_store({}, level_proj=False)
    with pytest.warns(UserWarning, match="Could not determine CRS"):
        with GroupReader(input=zarr.open_group(store, mode="r")) as src:
            assert src.get_group_metadata()["arrays"] == {}


@pytest.mark.asyncio
async def test_async_group_reader_multiscale_level_proj():
    """`proj` declared only on the multiscale level groups (direct parents of the arrays)."""
    store = _create_multiscale_store({}, level_proj=True)
    group = await zarr.api.asynchronous.open_group(store=store, mode="r")
    async with AsyncGroupReader(input=group) as src:
        arrays = (await src.get_group_metadata())["arrays"]
        assert len(arrays["data"]) == 2
        assert all(a["crs"] == CRS.from_epsg(32633) for a in arrays["data"])


def test_group_reader_proj_without_crs():
    """`proj` convention declared without any `proj:*` key (invalid) should raise."""
    store = _create_multiscale_store({}, level_proj=False)
    root = zarr.open_group(store, mode="r+")
    conventions = root.attrs["zarr_conventions"]
    root.attrs["zarr_conventions"] = [*conventions, proj_conventions]

    with pytest.raises(MissingCRS, match="no `proj:code`"):
        GroupReader(input=zarr.open_group(store, mode="r"))


def test_group_reader_multiscale_node_registration():
    """`spatial:registration` set on the parent group is applied, only once."""
    store = _create_multiscale_store(
        {"proj:code": "EPSG:32633", "spatial:registration": "node"}
    )
    group = zarr.open_group(store, mode="r")
    with GroupReader(input=group) as src:
        # Highest resolution level, shifted by half a pixel
        assert src.transform.c == 500000 - 5
        assert src.transform.f == 4200000 + 5
        assert src.bounds == (499995, 4199005, 500995, 4200005)

        for _ in range(2):
            GroupReader.get_group_metadata.cache_clear()
            transforms = [
                a["transform"] for a in src.get_group_metadata()["arrays"]["data"]
            ]
            assert sorted((t.c, t.f) for t in transforms) == [
                (500000 - 50, 4200000 + 50),
                (500000 - 5, 4200000 + 5),
            ]

    # Attributes are not modified
    assert group.attrs["multiscales"]["layout"][0]["spatial:transform"][2] == 500000


@pytest.mark.asyncio
async def test_async_group_reader_multiscale_node_registration():
    """`spatial:registration` set on the parent group is applied, only once."""
    store = _create_multiscale_store(
        {"proj:code": "EPSG:32633", "spatial:registration": "node"}
    )
    group = await zarr.api.asynchronous.open_group(store=store, mode="r")
    async with AsyncGroupReader(input=group) as src:
        assert src.transform.c == 500000 - 5
        for _ in range(2):
            AsyncGroupReader.get_group_metadata.cache_clear()
            transforms = [
                a["transform"] for a in (await src.get_group_metadata())["arrays"]["data"]
            ]
            assert sorted((t.c, t.f) for t in transforms) == [
                (500000 - 50, 4200000 + 50),
                (500000 - 5, 4200000 + 5),
            ]


def test_group_reader_multiscale_layout_order():
    """Layout order is not defined by the convention."""
    root_attributes = {
        "proj:code": "EPSG:32633",
        # NOTE: `spatial:bbox` is approximate, bounds are derived from the transform
        "spatial:bbox": [499999, 4198999, 501001, 4200001],
    }
    with GroupReader(
        input=zarr.open_group(_create_multiscale_store(root_attributes), mode="r")
    ) as src:
        bounds = src.bounds
        minzoom = src.get_minzoom()
        maxzoom = src.get_maxzoom()
        assert bounds == (500000, 4199000, 501000, 4200000)
        assert minzoom < maxzoom

    with GroupReader(
        input=zarr.open_group(
            _create_multiscale_store(root_attributes, reverse=True), mode="r"
        )
    ) as src:
        assert src.bounds == bounds
        assert src.get_minzoom() == minzoom
        assert src.get_maxzoom() == maxzoom


def _create_array_asset_store(
    nested: bool = False,
    group: str | None = None,
) -> zarr.storage.MemoryStore:
    """Create a 2 levels multiscale store where the layout assets are arrays.

    - nested=False: COG-style, `0` and `1` arrays are direct children of the multiscale group
      (`proj` declared on the multiscale group)
    - nested=True: `0/data` and `1/data` arrays within level groups
      (`proj` declared on the level groups only)

    Level `0` values are `1`, level `1` values are `2`.
    """
    store = zarr.storage.MemoryStore()
    levels = [
        ("0", 100, 1, Affine.translation(500000, 4200000) @ Affine.scale(10, -10)),
        ("1", 10, 2, Affine.translation(500000, 4200000) @ Affine.scale(100, -100)),
    ]

    attributes: dict[str, Any] = {
        "zarr_conventions": [spatial_conventions, multiscale_conventions],
        "spatial:dimensions": ["y", "x"],
        "multiscales": {
            "layout": [
                {
                    "asset": f"{name}/data" if nested else name,
                    "spatial:shape": [size, size],
                    "spatial:transform": list(transform)[:6],
                }
                for name, size, _, transform in levels
            ]
        },
    }
    if not nested:
        attributes["zarr_conventions"].append(proj_conventions)
        attributes["proj:code"] = "EPSG:32633"

    root = zarr.open_group(store, mode="w", zarr_format=3)
    ms_group = root.create_group(group, attributes=attributes) if group else root
    if not group:
        ms_group.attrs.update(attributes)

    for name, size, value, _ in levels:
        parent = ms_group
        array_name = name
        if nested:
            parent = ms_group.create_group(
                name,
                attributes={
                    "zarr_conventions": [proj_conventions],
                    "proj:code": "EPSG:32633",
                },
            )
            array_name = "data"

        arr = parent.create_array(
            array_name,
            shape=(size, size),
            dtype="float32",
            fill_value=0,
            dimension_names=["y", "x"],
        )
        arr[:] = numpy.full((size, size), value, dtype="float32")

    return store


def test_group_reader_multiscale_direct_array_assets():
    """COG-style layout: levels are arrays, directly within the multiscale group."""
    store = _create_array_asset_store(group="elevation")
    with GroupReader(input=zarr.open_group(store, mode="r")) as src:
        assert [
            (v["group"], v["name"], v["multiscale"]) for v in src.list_variables()
        ] == [("elevation", "elevation", True)]

        arrays = src.get_group_metadata("elevation")["arrays"]["elevation"]
        assert len(arrays) == 2
        assert all(a["crs"] == CRS.from_epsg(32633) for a in arrays)
        assert src.select_variable(arrays, max_size=10)["width"] == 10

        img = src.part(
            (500000, 4199000, 501000, 4200000),
            bounds_crs="EPSG:32633",
            dst_crs="EPSG:32633",
            variables=["elevation:elevation"],
            max_size=10,
        )
        # Lowest resolution level
        assert (img.array == 2).all()

    # Multiscale root group: variable named after the first layout asset
    GroupReader.get_group_metadata.cache_clear()
    GroupReader.list_variables.cache_clear()
    store = _create_array_asset_store()
    with GroupReader(input=zarr.open_group(store, mode="r")) as src:
        assert [v["name"] for v in src.list_variables()] == ["0"]
        assert len(src.get_group_metadata()["arrays"]["0"]) == 2


@pytest.mark.asyncio
async def test_async_group_reader_multiscale_direct_array_assets():
    """COG-style layout: levels are arrays, directly within the multiscale group."""
    store = _create_array_asset_store(group="elevation")
    group = await zarr.api.asynchronous.open_group(store=store, mode="r")
    async with AsyncGroupReader(input=group) as src:
        assert [
            (v["group"], v["name"], v["multiscale"]) for v in await src.list_variables()
        ] == [("elevation", "elevation", True)]

        arrays = (await src.get_group_metadata("elevation"))["arrays"]["elevation"]
        assert len(arrays) == 2
        assert all(a["crs"] == CRS.from_epsg(32633) for a in arrays)

        img = await src.part(
            (500000, 4199000, 501000, 4200000),
            bounds_crs="EPSG:32633",
            dst_crs="EPSG:32633",
            variables=["elevation:elevation"],
            max_size=10,
        )
        assert (img.array == 2).all()


def test_group_reader_multiscale_nested_array_assets():
    """`0/data` layout: levels are arrays within level groups declaring `proj`."""
    store = _create_array_asset_store(nested=True)
    with GroupReader(input=zarr.open_group(store, mode="r")) as src:
        arrays = src.get_group_metadata()["arrays"]
        assert list(arrays) == ["data"]
        assert len(arrays["data"]) == 2
        assert all(a["crs"] == CRS.from_epsg(32633) for a in arrays["data"])


@pytest.mark.asyncio
async def test_async_group_reader_multiscale_nested_array_assets():
    """`0/data` layout: levels are arrays within level groups declaring `proj`."""
    store = _create_array_asset_store(nested=True)
    group = await zarr.api.asynchronous.open_group(store=store, mode="r")
    async with AsyncGroupReader(input=group) as src:
        arrays = (await src.get_group_metadata())["arrays"]
        assert list(arrays) == ["data"]
        assert len(arrays["data"]) == 2
        assert all(a["crs"] == CRS.from_epsg(32633) for a in arrays["data"])
