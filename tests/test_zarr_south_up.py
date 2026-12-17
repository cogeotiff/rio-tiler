"""test zarr readers with a south-up grid (positive y step in the transform)."""

import numpy
import pytest
import zarr
from affine import Affine
from rasterio.crs import CRS

from rio_tiler.io.zarr import (
    ArrayReader,
    AsyncArrayReader,
    AsyncGroupReader,
    GroupReader,
)

from .utils import multiscale_conventions, proj_conventions, spatial_conventions

WGS84 = CRS.from_epsg(4326)
HEIGHT, WIDTH, RES = 40, 60, 0.25
BOUNDS = (-10.0, 20.0, 5.0, 30.0)

# value = 100 * row + col, with row 0 the southmost
SOUTH_UP = (
    numpy.arange(HEIGHT, dtype="float32")[:, None] * 100
    + numpy.arange(WIDTH, dtype="float32")
)[None]
NORTH_UP = SOUTH_UP[:, ::-1, :].copy()
SOUTH_UP_TRANSFORM = Affine.translation(-10, 20) @ Affine.scale(RES, RES)
NORTH_UP_TRANSFORM = Affine.translation(-10, 30) @ Affine.scale(RES, -RES)


@pytest.fixture(autouse=True)
def clear_group_metadata_cache():
    """Clear the (shared) group metadata caches between tests."""
    AsyncGroupReader.get_group_metadata.cache_clear()
    GroupReader.get_group_metadata.cache_clear()
    yield


def _array(store, path, data):
    arr = zarr.create_array(
        store,
        name=path,
        shape=data.shape,
        dtype="float32",
        fill_value=numpy.nan,
        dimension_names=["time", "y", "x"],
    )
    arr[:] = data
    return arr


def _array_store(south_up: bool):
    store = zarr.storage.MemoryStore()
    _array(store, "data", SOUTH_UP if south_up else NORTH_UP)
    return store


def _multiscale_store(south_up: bool):
    """Two levels, the second 2x coarser, with the same cells for both orientations."""
    full = SOUTH_UP if south_up else NORTH_UP
    coarse = SOUTH_UP[:, ::2, ::2]
    coarse = coarse if south_up else coarse[:, ::-1, :].copy()
    transform = SOUTH_UP_TRANSFORM if south_up else NORTH_UP_TRANSFORM

    store = zarr.storage.MemoryStore()
    root = zarr.open_group(
        store,
        mode="w",
        zarr_format=3,
        attributes={
            "zarr_conventions": [
                spatial_conventions,
                proj_conventions,
                multiscale_conventions,
            ],
            "proj:code": "EPSG:4326",
            "spatial:dimensions": ["y", "x"],
            "multiscales": {
                "layout": [
                    {
                        "asset": "0",
                        "spatial:shape": [HEIGHT, WIDTH],
                        "spatial:transform": list(transform)[:6],
                    },
                    {
                        "asset": "1",
                        "spatial:shape": [HEIGHT // 2, WIDTH // 2],
                        "spatial:transform": list(transform @ Affine.scale(2, 2))[:6],
                    },
                ]
            },
        },
    )
    for level, data in (("0", full), ("1", coarse)):
        group = root.create_group(
            level,
            attributes={
                "zarr_conventions": [spatial_conventions],
                "spatial:dimensions": ["y", "x"],
            },
        )
        _array(group.store, f"{level}/v", data)
    return store


def _assert_same_image(south, north):
    numpy.testing.assert_array_equal(south.array.mask, north.array.mask)
    numpy.testing.assert_array_equal(south.array.data, north.array.data)
    assert numpy.allclose(south.bounds, north.bounds)
    assert south.transform.almost_equals(north.transform)


def _array_reader(south_up: bool) -> ArrayReader:
    return ArrayReader(
        input=zarr.open_array(_array_store(south_up), path="data", mode="r"),
        crs=WGS84,
        transform=SOUTH_UP_TRANSFORM if south_up else NORTH_UP_TRANSFORM,
        spatial_dims=["y", "x"],
    )


def _group_reader(south_up: bool) -> GroupReader:
    return GroupReader(zarr.open_group(_multiscale_store(south_up), mode="r"))


@pytest.mark.parametrize(
    "make_reader,kwargs",
    [(_array_reader, {}), (_group_reader, {"variables": ["v"]})],
)
def test_south_up_sync(make_reader, kwargs):
    """A south-up grid reads the same as its north-up copy."""
    south, north = make_reader(True), make_reader(False)

    assert south.bounds == BOUNDS
    assert south.info().bounds == north.info().bounds

    preview = south.preview(**kwargs)
    assert preview.transform.e < 0
    # first row is the northmost
    assert preview.array[0, 0, 0] == 100 * (HEIGHT - 1)
    _assert_same_image(preview, north.preview(**kwargs))
    _assert_same_image(
        south.preview(max_size=16, **kwargs), north.preview(max_size=16, **kwargs)
    )
    _assert_same_image(
        south.part((-5, 22, 0, 27), **kwargs), north.part((-5, 22, 0, 27), **kwargs)
    )
    _assert_same_image(
        south.part((-5, 22, 0, 27), max_size=8, **kwargs),
        north.part((-5, 22, 0, 27), max_size=8, **kwargs),
    )
    _assert_same_image(south.tile(60, 52, 7, **kwargs), north.tile(60, 52, 7, **kwargs))

    point = south.point(-9.9, 20.1, **kwargs)
    assert point.array.tolist() == [0]
    assert point.array.tolist() == north.point(-9.9, 20.1, **kwargs).array.tolist()

    stats = south.statistics(**kwargs)
    assert stats == north.statistics(**kwargs)


@pytest.mark.asyncio
async def test_south_up_async():
    """A south-up grid reads the same as its north-up copy (async readers)."""
    readers = []
    for south_up in (True, False):
        transform = SOUTH_UP_TRANSFORM if south_up else NORTH_UP_TRANSFORM
        arr = await zarr.api.asynchronous.open_array(
            store=_array_store(south_up), path="data", mode="r"
        )
        readers.append(
            AsyncArrayReader(
                input=arr, crs=WGS84, transform=transform, spatial_dims=["y", "x"]
            )
        )
    south, north = readers
    assert south.bounds == BOUNDS
    _assert_same_image(await south.preview(), await north.preview())

    readers = []
    for south_up in (True, False):
        group = await zarr.api.asynchronous.open_group(
            store=_multiscale_store(south_up), mode="r"
        )
        readers.append(AsyncGroupReader(group))
    south, north = readers
    assert south.bounds == BOUNDS
    kwargs = {"variables": ["v"]}
    _assert_same_image(await south.preview(**kwargs), await north.preview(**kwargs))
    assert await south.statistics(**kwargs) == await north.statistics(**kwargs)
