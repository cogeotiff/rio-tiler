
!!! note

    This migration guide was generated with the help of Claude AI and may require review.

`rio-tiler` version 10.0 introduced [many breaking changes](../release-notes.md). This
document aims to help with migrating your code to use `rio-tiler` 10.0.

Changelog: https://github.com/cogeotiff/rio-tiler/compare/9.4.13..10.0.0


## Python and Dependencies

- Python **3.11** support has been removed (`rasterio>=1.5` requires Python >=3.12)
- `rasterio>=1.5.1` is now required
- `affine>=3.0` is now required

With `affine>=3.0`, using `*` for matrix multiplication is deprecated (`PendingDeprecationWarning`). Use `@` instead:

```python
from affine import Affine

# before (9.x)
transform = dataset.transform * Affine.translation(col_off, row_off)

# now (10.x)
transform = dataset.transform @ Affine.translation(col_off, row_off)
```


## `scales` and `offsets` Removed from ImageData and PointData

The `scales` and `offsets` attributes have been removed from the `ImageData` and `PointData` models. They are no longer accepted as init arguments, and they are no longer propagated through `create_from_list`, `rescale`, `apply_color_formula`, `reproject`, `resize`, `clip`, etc.

The `unscale` option of the readers is still available and still applies the **dataset's** scales/offsets to the output data.

```python
from rio_tiler.io import Reader

# before (9.x)
with Reader("cog.tif") as src:
    img = src.read()
    print(img.scales, img.offsets)
    >> [0.0001] [0.0]

# now (10.x)
with Reader("cog.tif") as src:
    img = src.read()
    img.scales
    >> AttributeError: 'ImageData' object has no attribute 'scales'

    # Option 1: let rio-tiler apply them
    img = src.read(unscale=True)

    # Option 2: get them from the dataset
    print(src.dataset.scales, src.dataset.offsets)
    >> (0.0001,) (0.0,)
```

```python
from rio_tiler.models import ImageData

# before (9.x)
img = ImageData(array, scales=[1.0], offsets=[0.0])

# now (10.x)
img = ImageData(array)
```


## `count` Removed from ImageData and PointData

The `count` attribute has been removed from the `ImageData` and `PointData` models. Because the models now support N-D data (see [N-D Support](#n-d-support-in-imagedata-and-pointdata)), the "number of bands" isn't always a single value anymore. Use the array shape instead:

```python
from rio_tiler.io import Reader

# before (9.x)
with Reader("cog.tif") as src:
    img = src.read()
    print(img.count)
    >> 3

# now (10.x)
with Reader("cog.tif") as src:
    img = src.read()
    print(img.array.shape[0])
    >> 3
```

This also applies to custom `MosaicMethodBase` implementations or any code that read `img.count` / `pt.count`.


## `ImageData.transform` and Read-Only Georeferencing

`ImageData.transform` is now an **attribute** instead of a property computed from `bounds`. All readers and `ImageData` methods forward the dataset's affine transform, so rotated/sheared transforms are kept. When not provided, it is still derived from `bounds` and the array shape at creation, but it is no longer re-computed when `array` or `bounds` change.

To keep the georeferencing consistent with the data:

- `ImageData.bounds`, `ImageData.crs` and `ImageData.transform` are **read-only** after creation (`attr.exceptions.FrozenAttributeError`)
- `ImageData.array` can only be replaced by an array with the same spatial shape (height, width), otherwise a `ValueError` is raised
- `PointData.coordinates`, `PointData.crs` and `PointData.pixel_location` are **read-only** after creation (`attr.exceptions.FrozenAttributeError`)

Create a new object to change them:

```python
import attr
from rio_tiler.models import ImageData

# before (9.x)
img.bounds = new_bounds
img.crs = new_crs

# now (10.x)
img = attr.evolve(img, bounds=new_bounds, crs=new_crs, transform=None)  # transform re-derived from bounds
# or
img = ImageData(img.array, bounds=new_bounds, crs=new_crs)
```

```python
# before (9.x)
img.array = img.array[:, 0:128, 0:128]

# now (10.x)
img.array = img.array[:, 0:128, 0:128]
>> ValueError: Cannot replace array of spatial shape (256, 256) with an array of spatial shape (128, 128), create a new ImageData instead.
```

Replacing the array with one of the same spatial shape (e.g. changing the values or the number of bands) still works.

`ImageData.create_from_list` no longer resizes the input `ImageData` arrays in place.


## Band Names and Descriptions in Mosaic Readers

`mosaic_reader`, `mosaic_point_reader` and `async_mosaic_reader` no longer forward the `band_names` and `band_descriptions` of the first asset to the output `ImageData`/`PointData`. The output uses the default values (`b1`, `b2`, ...) and the first asset's `band_descriptions` are stored in `metadata["band_descriptions"]`.

```python
from rio_tiler.io import Reader
from rio_tiler.mosaic import mosaic_reader

def tiler(asset, *args, **kwargs):
    with Reader(asset) as src:
        return src.tile(*args, **kwargs)

# before (9.x)
img, assets = mosaic_reader(["cog1.tif", "cog2.tif"], tiler, x, y, z)
print(img.band_descriptions)
>> ["red", "green", "blue"]

# now (10.x)
img, assets = mosaic_reader(["cog1.tif", "cog2.tif"], tiler, x, y, z)
print(img.band_descriptions)
>> ["b1", "b2", "b3"]

print(img.metadata["band_descriptions"])
>> ["red", "green", "blue"]

# restore the previous behavior
img.band_descriptions = img.metadata["band_descriptions"]
```


## N-D Support in ImageData and PointData

`ImageData` and `PointData` now accept N-D arrays with shape `(*leading, height, width)` (`(*leading,)` for `PointData`) and have a new `dimensions` attribute.

For 3D data (the default for all non-experimental readers), nothing changes: `dimensions` defaults to `["b", "y", "x"]` and `band_names`/`band_descriptions` are still `list[str]`.

```python
import numpy
from rio_tiler.models import ImageData

# 3D: same as 9.x
img = ImageData(numpy.ma.zeros((3, 256, 256)))
print(img.dimensions, img.band_names)
>> ['b', 'y', 'x'] ['b1', 'b2', 'b3']

# N-D (new in 10.x)
img = ImageData(
    numpy.ma.zeros((2, 3, 256, 256)),
    dimensions=["time", "band", "y", "x"],
)
print(img.is_nd)
>> True

print(img.band_names)
>> {'time': ['time1', 'time2'], 'band': ['band1', 'band2', 'band3']}
```

The band names of 3D data are derived from the first dimension name (`{dimension}{n}`), so data created with a custom `dimensions` will have different band names (and expressions must use them):

```python
img = ImageData(numpy.ma.zeros((2, 256, 256)), dimensions=["band", "y", "x"])
print(img.band_names)
>> ['band1', 'band2']

img.apply_expression("band1/band2")
```

!!! important

    Expressions, colormaps, color formulas, `rescale`, `statistics`, `to_raster` and image rendering (except `NPY`/`NPZ` formats) only work with 3D data and raise a `ValueError` for N-D data. Use `ImageData.reduce()` (or `sel` in the zarr readers) to get back to 3D data first.

If your code assumes `band_names`/`band_descriptions` are always lists (e.g. in a custom reader or a titiler dependency), make sure to handle the `dict` case (or check `img.is_nd`).


## GeoTIFF, Zarr and Async STAC Readers Moved to `rio_tiler.io`

The async-geotiff, zarr and async STAC readers are no longer experimental and have moved from `rio_tiler.experimental` to `rio_tiler.io`:

- `rio_tiler.experimental.geotiff` -> `rio_tiler.io.geotiff`
- `rio_tiler.experimental.zarr` -> `rio_tiler.io.zarr`
- `rio_tiler.experimental.async_stac.AsyncSTACReader` -> `rio_tiler.io.stac.AsyncSTACReader`

```python
# before (9.x)
from rio_tiler.experimental.geotiff import Reader
from rio_tiler.experimental.zarr import AsyncGroupReader
from rio_tiler.experimental.async_stac import AsyncSTACReader

# now (10.x)
from rio_tiler.io.geotiff import Reader
from rio_tiler.io.zarr import AsyncGroupReader
from rio_tiler.io import AsyncSTACReader
```

The geotiff and zarr readers still require their optional dependencies (`rio-tiler[geotiff]`, `rio-tiler[zarr]`), so they are not exported in `rio_tiler.io`.

## Deprecated `ZarrReader` Removed

The xarray-based `rio_tiler.experimental._zarr.ZarrReader` (deprecated since 9.x) has been **removed**. Use the zarr-python based `rio_tiler.io.zarr.GroupReader` (or `AsyncGroupReader`), or open the dataset with xarray and use `rio_tiler.io.XarrayReader`:

```python
# before (9.x)
from rio_tiler.experimental._zarr import ZarrReader

with ZarrReader("s3://bucket/dataset.zarr") as src:
    img = src.tile(x, y, z, variable="temperature", sel=["time=2022-01-01"])

# now (10.x)
import xarray
from rio_tiler.io import XarrayReader

ds = xarray.open_zarr("s3://bucket/dataset.zarr", decode_coords="all")
da = ds["temperature"].sel(time="2022-01-01")
with XarrayReader(da) as src:
    img = src.tile(x, y, z)
```

## Other Deprecated Code Removed

### `MultiBandReader`

`rio_tiler.io.base.MultiBandReader` (deprecated since 9.0) has been **removed** and is no longer exported in `rio_tiler.io`. Use `MultiBaseReader` and model each band file as an asset:

```python
# before (9.x)
from rio_tiler.io import MultiBandReader

class MyReader(MultiBandReader):
    def _get_band_url(self, band: str) -> str:
        ...

with MyReader("my_dataset") as src:
    img = src.tile(x, y, z, bands=["B01", "B02"])

# now (10.x)
from rio_tiler.io import MultiBaseReader

class MyReader(MultiBaseReader):
    def _get_asset_info(self, asset):
        ...

with MyReader("my_dataset") as src:
    img = src.tile(x, y, z, assets=["B01", "B02"])
```

### `asset_indexes` in `MultiBaseReader`

The `asset_indexes` option was removed in 9.0, but `MultiBaseReader`/`AsyncMultiBaseReader` methods still accepted it, dropped it and emitted a `DeprecationWarning`. It is no longer handled: like any other keyword argument it is forwarded to the asset reader, which will raise a `TypeError`. Use the asset options syntax instead:

```python
# before (9.x) - ignored with a DeprecationWarning
img = src.tile(x, y, z, assets=["visual"], asset_indexes={"visual": (1, 2, 3)})

# now (10.x)
img = src.tile(x, y, z, assets=[{"name": "visual", "indexes": [1, 2, 3]}])
```

### `PixelSelectionMethod.lastbandhight`

The `lastbandhight` typo alias has been **removed**. Use `PixelSelectionMethod.lastbandhigh` (or `PixelSelectionMethod["lastbandhigh"]`).

### `chunk_size` in `async_mosaic_reader`

The deprecated (and ignored) `chunk_size` option has been **removed** from `rio_tiler.mosaic.reader.async_mosaic_reader`. All assets are processed at once. Passing `chunk_size=` is now forwarded to the `reader` callable.

The synchronous `mosaic_reader` and `mosaic_point_reader` still support `chunk_size`.

## Zarr Readers

The zarr readers (`ArrayReader`, `AsyncArrayReader`, `GroupReader`, `AsyncGroupReader`) have been refactored to use **named dimensions**.

### Array Readers Init Options

- `band_names` has been **removed**. Band descriptions are now derived from the coordinates of the non-spatial dimensions (fallback to `{dimension}{n}`)
- `dimensions` is **new** (defaults to the zarr `dimension_names` metadata, which is now required)
- `spatial_dims` is **new** (`[y_dim, x_dim]`, defaults to `spatial:dimensions` from the `spatial` zarr-convention). Y/X no longer need to be the last two axes
- `coordinates` now holds the full `coords:coordinates` mapping (`{dimension: {...}}`) instead of the coordinate of the first non-spatial dimension
- 2D and 3D arrays are no longer the only supported shapes: any array with `>=2` dimensions can be read

```python
from rio_tiler.io.zarr import ArrayReader

# before (9.x)
with ArrayReader(
    array,  # shape (3, height, width)
    crs=crs,
    transform=transform,
    band_names=["red", "green", "blue"],
) as src:
    ...

# now (10.x)
with ArrayReader(
    array,  # shape (3, height, width)
    crs=crs,
    transform=transform,
    dimensions=["band", "y", "x"],  # if not in the zarr metadata
    spatial_dims=["y", "x"],  # if not set by the `spatial` zarr-convention
    coordinates={
        "band": {"type": "inline", "values": ["red", "green", "blue"]},
    },
) as src:
    ...
```

### `indexes` replaced by `sel`

The `indexes` option has been **removed** from all the zarr readers' methods (`read`, `tile`, `part`, `preview`, `point`, `feature`, `statistics`). Non-spatial dimensions are now selected with an xarray-like `sel` option, a list of `Selector` (`{"dimension": str, "values": Any, "method": str | None}`):

- `values`: `value | list | slice`, selection using the `coordinates` values (or positions when a dimension has no coordinates). A scalar drops the dimension
- `method` (per dimension): `None` (exact match, default), `nearest`, `pad`/`ffill` or `backfill`/`bfill`

```python
# before (9.x)
with ArrayReader(array, band_names=["red", "green", "blue"]) as src:
    img = src.tile(x, y, z, indexes=[1, 2])

# now (10.x)
with ArrayReader(array) as src:  # dimensions: ["band", "y", "x"]
    # select by coordinate values
    img = src.tile(x, y, z, sel=[{"dimension": "band", "values": ["red", "green"]}])

    # or by position, when the dimension has no coordinates
    img = src.tile(x, y, z, sel=[{"dimension": "band", "values": [0, 1]}])

    # inexact match on a time dimension
    img = src.tile(
        x, y, z, sel=[{"dimension": "time", "values": "2025-01-15", "method": "nearest"}]
    )
```

Unselected non-spatial dimensions are kept, so readers now return `(*non-spatial dims, height, width)` data, which can be N-D. The selected labels are stored in `ImageData.metadata["selected"]`.

### Expressions and Statistics Keys

Band names are now derived from the name of the non-spatial dimension instead of always being `b{n}`. Expressions and `statistics()` keys must use them:

```python
# before (9.x)
with ArrayReader(array) as src:  # shape (3, height, width)
    img = src.tile(x, y, z, expression="b1/b2")
    stats = src.statistics()
    print(list(stats))
    >> ["b1", "b2", "b3"]

# now (10.x)
with ArrayReader(array) as src:  # dimensions: ["band", "y", "x"]
    img = src.tile(x, y, z, expression="band1/band2")
    stats = src.statistics()
    print(list(stats))
    >> ["band1", "band2", "band3"]
```

!!! note

    2D arrays (`(y, x)`, or reduced to 2D with a scalar `sel`) still use the default `b` dimension (`b1`).

### `info()` Response

- `dimensions` now returns the reader's `dimensions` attribute
- per-band metadata (`band_metadata`, `band_descriptions`) is no longer listed
- new `dimensions_count` (`{dimension: size}`)
- new `coordinates` (`{dimension: labels}`) when called with `with_coordinates=True`

```python
# now (10.x)
with ArrayReader(array) as src:
    info = src.info(with_coordinates=True)
    print(info.dimensions_count)
    >> {'time': 12, 'y': 1024, 'x': 1024}
```

### Group Readers: Variables Stacking

`GroupReader` and `AsyncGroupReader` now stack the variables along a new `variables` dimension (using `ImageData.create_from_list(..., stack_on_dim="variables")`) instead of concatenating them along the band dimension.

- when all the variables are 2D, the output is 3D with dimensions `["variables", y, x]`
- otherwise the output is N-D with dimensions `["variables", *non-spatial dims, y, x]`
- when only one variable is requested, its data is returned as is (no `variables` dimension)

The variable names are stored in `band_descriptions`, while `band_names` are `variables1`, `variables2`, ..., which are the names to use in expressions or to access `statistics()` results.

```python
from rio_tiler.io.zarr import GroupReader

# before (9.x)
with GroupReader(group) as src:
    img = src.tile(
        x, y, z,
        variables=["b08", "b04"],
        expression="(b1-b2)/(b1+b2)",
    )

# now (10.x)
with GroupReader(group) as src:
    img = src.tile(
        x, y, z,
        variables=["b08", "b04"],
        expression="(variables1-variables2)/(variables1+variables2)",
    )

    img = src.tile(x, y, z, variables=["b04", "b03", "b02"])
    print(img.dimensions)
    >> ['variables', 'y', 'x']

    print(img.band_names, img.band_descriptions)
    >> ['variables1', 'variables2', 'variables3'] ['b04', 'b03', 'b02']
```

### Custom Array Reader Subclasses

The internal `_read` method signature changed from `_read(row_slice=, col_slice=, indexes=)` to `_read(y_slice=, x_slice=, sel=)`, and reads now use zarr's `get_orthogonal_selection`.


## Out of Range `indexes` Raise `IndexError`

All readers now raise an `IndexError` (with the same `band index {idx} out of range` message as rasterio) when `indexes` (or bands in an `expression`) are out of the dataset's band range.

For `XarrayReader`, this replaces the `AssertionError` (`indexes=0`) and `ValueError` (2D arrays) previously raised:

```python
from rio_tiler.io import XarrayReader

# before (9.x)
with XarrayReader(da) as src:  # 2D DataArray
    try:
        src.statistics(indexes=2)
    except ValueError:
        ...

# now (10.x)
with XarrayReader(da) as src:
    try:
        src.statistics(indexes=2)
    except IndexError:
        ...
```


## `minzoom`/`maxzoom` Properties Deprecated

Accessing the `minzoom`/`maxzoom` properties of single-dataset readers (`Reader`, `ImageReader`, `XarrayReader`, `GeoArrayReader`, `rio_tiler.io.geotiff.Reader`, zarr Array and Group readers) emits a `DeprecationWarning`. Use the new `get_minzoom()`/`get_maxzoom()` methods (`await`-ed for async readers).

```python
# before (9.x)
with Reader("cog.tif") as src:
    minzoom, maxzoom = src.minzoom, src.maxzoom

# now (10.x)
with Reader("cog.tif") as src:
    minzoom, maxzoom = src.get_minzoom(), src.get_maxzoom()

# async readers
from rio_tiler.io.geotiff import Reader as GeoTIFFReader

async with GeoTIFFReader(geotiff) as src:
    minzoom = await src.get_minzoom()
```

`MultiBaseReader` (e.g. `STACReader`) and the zarr Group readers can compute the zoom range from their assets/variables. Without `assets`, `MultiBaseReader` returns the user-defined `minzoom`/`maxzoom` (if set), else its default zoom levels. Without `variables`, the zarr Group readers return the group's zoom levels.

```python
with STACReader("item.json") as stac:
    stac.get_minzoom()                       # user-defined or default minzoom
    stac.get_minzoom(assets=["red", "nir"])  # lowest minzoom of the assets
    stac.get_maxzoom(assets=["red", "nir"])  # highest maxzoom of the assets

with GroupReader(group) as src:
    src.get_minzoom()                          # default minzoom (based on group's metadata)
    src.get_maxzoom(variables=["temperature"])
```

`MultiBaseReader.minzoom`/`maxzoom` and mosaic backends' `minzoom`/`maxzoom` stay plain attributes (not deprecated).

## New Features

### `ImageData.reduce` / `PointData.reduce`

Reduce N-D data along a non-spatial dimension. Reduced dimensions are listed in `metadata["reduced"]`.

```python
import numpy

with ArrayReader(array) as src:  # dimensions: ["time", "band", "y", "x"]
    img = src.preview()
    print(img.dimensions)
    >> ['time', 'band', 'y', 'x']

    img = img.reduce("time", numpy.ma.mean)
    print(img.dimensions, img.metadata["reduced"])
    >> ['band', 'y', 'x'] ['time']

    # back to 3D: expressions, rendering, statistics... work again
    img.render(img_format="PNG")
```

### `stack_on_dim` in `create_from_list`

`ImageData.create_from_list` and `PointData.create_from_list` accept a `stack_on_dim` option to stack data along a new leading dimension instead of concatenating them along the first dimension:

```python
from rio_tiler.models import ImageData

img = ImageData.create_from_list([img1, img2], stack_on_dim="time")
print(img.dimensions)
>> ['time', 'y', 'x']  # 2D inputs (`(1, y, x)` with a `b` dimension)
# or
>> ['time', 'b', 'y', 'x']  # multi-band inputs
```

### `resampling_method` in Zarr Array Readers `tile`

The zarr Array readers' `tile` method now accepts a `resampling_method` option.

### Per-variable `sel` in Zarr Group Readers

The zarr Group readers' `variables` option accepts `{"name": str, "sel": [...]}` dicts (`VariableWithOptions`) to select different non-spatial values for each variable. A variable's `sel` replaces the method's `sel` for that variable only (see [Per-variable selection](../geozarr.md#per-variable-selection)):

```python
from rio_tiler.io.zarr import GroupReader

with GroupReader(group) as src:
    img = src.preview(
        variables=[
            {"name": "data:a", "sel": [{"dimension": "time", "values": "2025-01-01"}]},
            "data:b",  # uses the method's `sel`
        ],
        sel=[{"dimension": "time", "values": "2025-02-01"}],
    )
    print(img.band_descriptions)
    >> ['data:a', 'data:b']
```

### Coordinate Arrays in Zarr Readers

The zarr readers support zarr-coords `type: "array"` coordinates: the values of a non-spatial dimension are read from a 1D array in the same store. They are used for `sel` and band descriptions like `inline`/`interval` coordinates. See [Coordinate arrays](../geozarr.md#coordinate-arrays).

```python
from rio_tiler.io.zarr import ArrayReader

with ArrayReader(
    array,  # dimensions: ["time", "lat", "lon"]
    coordinates={"time": {"type": "array", "path": "../time"}},  # relative to `array`
) as src:
    img = src.tile(x, y, z, sel=[{"dimension": "time", "values": "2025-01-01"}])
```

### Rotated Affine Transforms

The `rio_tiler.io.geotiff`, `rio_tiler.io.zarr`, `rio_tiler.experimental.rasterio` readers and `GeoArrayReader` now support rotated affine transforms (e.g. 90° rotations no longer raise `ZeroDivisionError`).

`rio_tiler.utils.window_from_bounds` is a rotation-aware alternative to `rasterio.windows.from_bounds`:

```python
from rio_tiler.utils import window_from_bounds

window = window_from_bounds(*bounds, transform=dataset.transform)
```

It raises a `rasterio.errors.WindowError` for inverted bounds (`left > right` or `bottom > top`).

### `rio_tiler.utils.run_sync`

Run a blocking function in a worker thread (`asyncio.to_thread`), forwarding the active rasterio environment. The async readers (`rio_tiler.io.geotiff.Reader`, `rio_tiler.io.zarr.AsyncArrayReader`) and `AsyncBaseBackend` now use it for warp/reproject/resize/rasterize operations to avoid blocking the event loop.

```python
from rio_tiler.utils import run_sync

img = await run_sync(img.resize, 512, 512)
```


## Migration Checklist

1. **Upgrade Python and dependencies** - Python >=3.12, `rasterio>=1.5.1`, `affine>=3.0` (use `@` instead of `*` for `Affine` multiplication)

2. **Remove `scales`/`offsets` usage** - Stop passing them to `ImageData`/`PointData`, use `unscale=True` or read them from the dataset

3. **Replace `.count`** - Use `img.array.shape[0]` (or `img.dimensions`/`img.array.shape` for N-D data)

4. **Stop mutating `ImageData`/`PointData` georeferencing** - `bounds`, `crs`, `transform` (and `PointData.coordinates`, `pixel_location`) are read-only, and `ImageData.array` must keep its spatial shape: create a new object instead

5. **Update mosaic band descriptions handling** - Read the first asset's descriptions from `img.metadata["band_descriptions"]`

6. **Handle N-D data** - If you consume `ImageData`/`PointData` from the zarr readers, `band_names`/`band_descriptions` can be `dict`; check `img.is_nd` and use `reduce()` before rendering

7. **Update zarr Array readers init** - Replace `band_names` with `coordinates` and set `dimensions`/`spatial_dims` if not in the zarr metadata

8. **Replace `indexes` with `sel`** - In all zarr readers' methods

9. **Update zarr expressions and statistics keys** - Use `{dimension}{n}` (e.g. `band1`) for Array readers and `variables{n}` for Group readers

10. **Update custom zarr reader subclasses** - `_read(row_slice=, col_slice=)` -> `_read(y_slice=, x_slice=, sel=)`

11. **Update imports** - `rio_tiler.experimental.geotiff` -> `rio_tiler.io.geotiff`, `rio_tiler.experimental.zarr` -> `rio_tiler.io.zarr`, `rio_tiler.experimental.async_stac` -> `rio_tiler.io.stac`

12. **Catch `IndexError` for invalid `indexes`** - `XarrayReader` no longer raises `AssertionError`/`ValueError`

13. **Replace `rio_tiler.experimental._zarr.ZarrReader`** - Use `rio_tiler.io.zarr.GroupReader`/`AsyncGroupReader` or `rio_tiler.io.XarrayReader`

14. **Remove other deprecated usages** - `MultiBandReader` -> `MultiBaseReader`, `asset_indexes=` -> `assets=[{"name": ..., "indexes": [...]}]`, `PixelSelectionMethod.lastbandhight` -> `lastbandhigh`, drop `chunk_size=` from `async_mosaic_reader`

15. **Replace `.minzoom`/`.maxzoom`** - Use `get_minzoom()`/`get_maxzoom()` on readers (deprecated properties emit a `DeprecationWarning`)
