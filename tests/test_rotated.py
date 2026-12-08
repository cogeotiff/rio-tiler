"""Test readers with rotated affine transforms."""

import numpy
import pytest
import rasterio
import xarray
import zarr
from affine import Affine
from async_geotiff import GeoTIFF
from obstore.store import LocalStore
from rasterio.crs import CRS
from rasterio.errors import WindowError
from rasterio.windows import from_bounds as rio_window_from_bounds

from rio_tiler.errors import PointOutsideBounds
from rio_tiler.experimental.rasterio import Reader as ExperimentalReader
from rio_tiler.experimental.xarray import GeoArrayReader
from rio_tiler.io.geotiff import Reader as GeoTIFFReader
from rio_tiler.io.zarr import ArrayReader, AsyncArrayReader
from rio_tiler.utils import window_from_bounds

CRS_UTM = CRS.from_epsg(32631)
HEIGHT, WIDTH = 100, 200
DATA = numpy.arange(HEIGHT * WIDTH, dtype="float32").reshape(HEIGHT, WIDTH)

# 10m pixels rotated by 30° and 90° (`a = e = 0`)
# - expected `part` output shape for the full dataset bounds (in dataset resolution)
ROTATIONS = [
    pytest.param(30, (187, 223), id="rot30"),
    pytest.param(90, (200, 100), id="rot90"),
]


def _transform(rotation: float) -> Affine:
    return (
        Affine.translation(500000, 5000000)
        @ Affine.rotation(rotation)
        @ Affine.scale(10, -10)
    )


def _outside_point(rotation: float, bounds) -> tuple[float, float] | None:
    """Point within the dataset bounds but outside the rotated array footprint."""
    if rotation == 90:
        # NOTE: with a 90° rotation the footprint is the bounds
        return None

    return bounds[0] + 1, bounds[1] + 1


@pytest.fixture
def geotiff_path(tmp_path):
    """Create rotated GeoTIFFs."""

    def _create(rotation: float) -> str:
        path = tmp_path / f"rot{rotation}.tif"
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=WIDTH,
            height=HEIGHT,
            count=1,
            dtype="float32",
            crs=CRS_UTM,
            transform=_transform(rotation),
            tiled=True,
            blockxsize=64,
            blockysize=64,
        ) as dst:
            dst.write(DATA[None])

        return str(path)

    return _create


def _check_part(img, shape):
    assert img.array.shape == (1, *shape)
    # output is north-up, at the dataset resolution (10m)
    assert img.transform.b == 0
    assert img.transform.d == 0
    assert img.transform.a == pytest.approx(10, abs=0.05)
    assert img.transform.e == pytest.approx(-10, abs=0.05)


@pytest.mark.parametrize("rotation", [0, 30, 90, -45])
def test_window_from_bounds(rotation):
    """window_from_bounds should support rotated transforms."""
    transform = _transform(rotation)
    bounds = rasterio.transform.array_bounds(HEIGHT, WIDTH, transform)
    window = window_from_bounds(*bounds, transform=transform)

    if rotation == 0:
        assert window == rio_window_from_bounds(*bounds, transform=transform)

    # the window covers the full array (and more for non right-angle rotation)
    assert window.col_off <= 1e-6
    assert window.row_off <= 1e-6
    assert window.col_off + window.width >= WIDTH - 1e-6
    assert window.row_off + window.height >= HEIGHT - 1e-6

    # inverted bounds
    left, bottom, right, top = bounds
    with pytest.raises(WindowError):
        window_from_bounds(right, bottom, left, top, transform=transform)

    with pytest.raises(WindowError):
        window_from_bounds(left, top, right, bottom, transform=transform)


@pytest.mark.parametrize("rotation,shape", ROTATIONS)
def test_geoarray_reader(rotation, shape):
    """GeoArrayReader with rotated transform."""
    transform = _transform(rotation)
    arr = xarray.DataArray(DATA, dims=("y", "x"))
    with GeoArrayReader(arr, transform=transform, crs=CRS_UTM) as src:
        _check_part(src.part(src.bounds, bounds_crs=CRS_UTM), shape)

        img = src.preview(max_size=50)
        # preview keeps the rotation
        assert img.transform.b != 0

        x, y = transform * (50.5, 50.5)
        assert src.point(x, y, coord_crs=CRS_UTM).data[0] == DATA[50, 50]

        if outside := _outside_point(rotation, src.bounds):
            with pytest.raises(PointOutsideBounds):
                src.point(*outside, coord_crs=CRS_UTM)


@pytest.mark.parametrize("rotation,shape", ROTATIONS)
def test_zarr_array_reader(rotation, shape):
    """zarr ArrayReader with rotated transform."""
    transform = _transform(rotation)
    arr = zarr.create(
        store=zarr.storage.MemoryStore(),
        shape=(HEIGHT, WIDTH),
        chunks=(50, 50),
        dtype="float32",
        dimension_names=("y", "x"),
    )
    arr[:] = DATA

    with ArrayReader(
        input=arr, crs=CRS_UTM, transform=transform, spatial_dims=["y", "x"]
    ) as src:
        assert src.get_minzoom() == src.get_maxzoom()

        _check_part(src.part(src.bounds, bounds_crs=CRS_UTM), shape)

        img = src.part(src.bounds, bounds_crs=CRS_UTM, max_size=64)
        assert max(img.array.shape) == 64

        x, y = transform * (50.5, 50.5)
        assert src.point(x, y, coord_crs=CRS_UTM).data[0] == DATA[50, 50]

        if outside := _outside_point(rotation, src.bounds):
            with pytest.raises(PointOutsideBounds):
                src.point(*outside, coord_crs=CRS_UTM)


@pytest.mark.asyncio
@pytest.mark.parametrize("rotation,shape", ROTATIONS)
async def test_zarr_async_array_reader(rotation, shape):
    """zarr AsyncArrayReader with rotated transform."""
    transform = _transform(rotation)
    store = zarr.storage.MemoryStore()
    arr = zarr.create(
        store=store,
        shape=(HEIGHT, WIDTH),
        chunks=(50, 50),
        dtype="float32",
        dimension_names=("y", "x"),
    )
    arr[:] = DATA
    async_arr = await zarr.api.asynchronous.open_array(store=store, mode="r")

    async with AsyncArrayReader(
        input=async_arr, crs=CRS_UTM, transform=transform, spatial_dims=["y", "x"]
    ) as src:
        _check_part(await src.part(src.bounds, bounds_crs=CRS_UTM), shape)

        x, y = transform * (50.5, 50.5)
        pt = await src.point(x, y, coord_crs=CRS_UTM)
        assert pt.data[0] == DATA[50, 50]

        if outside := _outside_point(rotation, src.bounds):
            with pytest.raises(PointOutsideBounds):
                await src.point(*outside, coord_crs=CRS_UTM)


@pytest.mark.parametrize("rotation,shape", ROTATIONS)
def test_experimental_rasterio_reader(geotiff_path, rotation, shape):
    """experimental rasterio Reader with rotated transform."""
    with ExperimentalReader(geotiff_path(rotation)) as src:
        _check_part(src.part(src.bounds, bounds_crs=CRS_UTM), shape)

        x, y = src.transform * (50.5, 50.5)
        assert src.point(x, y, coord_crs=CRS_UTM).data[0] == DATA[50, 50]
        assert (
            src.point(x, y, coord_crs=CRS_UTM, interpolate=True).data[0] == DATA[50, 50]
        )

        if outside := _outside_point(rotation, src.bounds):
            with pytest.raises(PointOutsideBounds):
                src.point(*outside, coord_crs=CRS_UTM)


@pytest.mark.asyncio
@pytest.mark.parametrize("rotation,shape", ROTATIONS)
async def test_geotiff_reader(geotiff_path, rotation, shape):
    """async GeoTIFF Reader with rotated transform."""
    path = geotiff_path(rotation)
    prefix, name = path.rsplit("/", 1)
    geotiff = await GeoTIFF.open(name, store=LocalStore(prefix))
    async with GeoTIFFReader(geotiff) as src:
        _check_part(await src.part(src.bounds, bounds_crs=CRS_UTM), shape)

        x, y = src.transform * (50.5, 50.5)
        pt = await src.point(x, y, coord_crs=CRS_UTM)
        assert pt.data[0] == DATA[50, 50]

        if outside := _outside_point(rotation, src.bounds):
            with pytest.raises(PointOutsideBounds):
                await src.point(*outside, coord_crs=CRS_UTM)
