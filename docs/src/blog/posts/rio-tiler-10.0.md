---
date:
  created: 2026-11-27
  updated: 2026-12-08
authors:
  - vincentsarago
categories:
  - Releases
slug: rio-tiler-10-0
---

# rio-tiler 10.0 is almost here

rio-tiler 10 is almost ready, and pre-releases are available on PyPI. It brings many breaking
changes and new features. We will keep this post up to date until `10.0.0` is out.

The async-geotiff, zarr-python and async STAC readers leave `experimental`. zarr-python readers now use named
dimensions, `ImageData` supports N-D data, and the readers that don't use GDAL's `WarpedVRT`
now warp in a single pass and pick overviews with GDAL's rule.

<!-- more -->

!!! note

    This post was written with the help of [Claude Code](https://claude.com/claude-code) (Anthropic).

!!! warning "Pre-releases"

    The API can still change before `10.0.0`. Please don't pin pre-releases
    in production yet.

    `pip` doesn't install pre-releases by default. To try the latest one, ask for it:

    ```bash
    python -m pip install --pre rio-tiler
    ```

    Please test it with your code and tell us what breaks, in a
    [GitHub issue](https://github.com/cogeotiff/rio-tiler/issues/new/choose).

---

## Read the migration guide first

rio-tiler 10 has **breaking changes**. The
[v9.0 → v10.0 migration guide](../../migrations/v10_migration.md) lists each one with
"before" and "after" code, and ends with a checklist.

The changes that affect most users:

- Python **>=3.12**, `rasterio>=1.5.1` and `affine>=3.0` are now required. Use `@` instead of
  `*` to multiply `Affine` matrices.
- `ImageData` and `PointData` no longer have `scales`, `offsets` and `count` attributes.
- `ImageData.bounds`, `crs` and `transform` (and `PointData.coordinates`, `crs` and
  `pixel_location`) are read-only. `ImageData.array` can only be replaced by an array with the
  same height and width. Create a new object to change them.
- Mosaic readers no longer copy the first asset's `band_names` and `band_descriptions` to the
  output. The descriptions are in `metadata["band_descriptions"]`.
- The zarr-python readers replace `indexes` with `sel`, and `band_names` with `coordinates`.
- APIs deprecated in 9.x are removed: `MultiBandReader` (use `MultiBaseReader`),
  `rio_tiler.experimental._zarr.ZarrReader`, the `lastbandhight` pixel selection alias and the
  `chunk_size` option of `async_mosaic_reader`.
- `MultiBaseReader` no longer drops the `asset_indexes` option. It is passed to the asset reader,
  which raises a `TypeError`. Use `assets=[{"name": "asset", "indexes": [1, 2]}]` instead.
- All readers raise `IndexError` for out-of-range band indexes.
- Reads and warps are limited to 1GB output arrays (`RIO_TILER_MAX_ARRAY_SIZE`). Larger reads
  raise `MaxArraySizeError`.

If you only use `rio_tiler.io.Reader` or `STACReader` with COGs, the first four points and the
`asset_indexes` change are probably all you need to check.

The full list is in the [release notes](../../release-notes.md).

---

## New features

### The new readers are no longer experimental

The async-geotiff, zarr-python and async STAC readers moved from `rio_tiler.experimental` to
`rio_tiler.io`:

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

They still need their optional dependencies: `rio-tiler[geotiff]` and `rio-tiler[zarr]`.

See [async-geotiff Reader](../../async-geotiff.md), [GeoZarr Readers](../../geozarr.md) and
[Async-STAC Reader](../../async-stac.md).

### zarr-python readers: named dimensions and `sel`

The zarr-python readers (`ArrayReader`, `AsyncArrayReader`, `GroupReader`, `AsyncGroupReader`) now
work with **named dimensions**, like xarray.

You select non-spatial dimensions with `sel`, by coordinate label (or by position when a
dimension has no coordinates). `method` allows inexact matches (`nearest`, `pad`/`ffill`,
`backfill`/`bfill`):

```python
img = await src.tile(
    x, y, z,
    sel=[{"dimension": "time", "values": "2025-01-15", "method": "nearest"}],
)
print(img.metadata["selected"])
```

Other changes:

- Y/X don't need to be the last two axes anymore. Set them with `spatial_dims`, or let the
  reader read them from the `spatial` zarr-convention.
- Band descriptions come from the coordinates (`coords:coordinates`).
- Coordinates can be `inline`, `interval` or `array`: an `array` coordinate points to a 1D
  array in the same store holding the values (e.g. a `time` array next to the data).
- Group readers stack variables along a new `variables` dimension.
- Group readers accept a different `sel` for each variable:
  `variables=[{"name": "sst", "sel": [{"dimension": "time", "values": "2025-01-01"}]}, "chl"]`.
  A variable without its own `sel` uses the method's `sel`.
- `list_variables()` returns `selectable_dimensions` for each variable: the values you can pass
  to `sel`.
- Group metadata is cached and shared by all readers. Concurrent calls share one request. You can
  set the cache size and TTL with `RIO_TILER_ZARR_METADATA_CACHE_MAXSIZE` and
  `RIO_TILER_ZARR_METADATA_CACHE_TTL`.
- `AsyncGroupReader` fetches the multiscale levels concurrently.
- `part()` reads only the pixels it needs, not the whole neighbouring chunks.

### N-D `ImageData` and `PointData`

`ImageData` and `PointData` accept arrays of shape `(*leading, height, width)`, with a new
`dimensions` attribute. A Zarr array with `time` and `band` dimensions can now be read in one
call:

```python
img = await src.preview()
print(img.dimensions)
>> ['time', 'band', 'y', 'x']

print(img.band_names)
>> {'time': ['time1', 'time2'], 'band': ['band1', 'band2', 'band3']}
```

Use `reduce()` to get back to 3D data:

```python
import numpy

img = img.reduce("time", numpy.ma.mean)
print(img.dimensions)
>> ['band', 'y', 'x']

img.render(img_format="PNG")
```

Expressions, colormaps, `rescale`, statistics and rendering (except `NPY`/`NPZ`) only work with
3D data. They raise a `ValueError` for N-D data.

`create_from_list()` also has a new `stack_on_dim` option. It stacks images along a new
dimension, instead of concatenating their bands.

For 3D data, nothing changes: `dimensions` is `["b", "y", "x"]` and band names are still
`b1`, `b2`, ...

### Single-pass warping and GDAL's overview rule

The async-geotiff, zarr-python and Xarray readers don't use GDAL's `WarpedVRT`. They read native pixels,
then warp them in memory. In 10.0:

- **Single pass.** `rio_tiler._warp.warp` warps the source pixels directly onto the output
  grid. Before, it reprojected at native resolution and then resized.
- **GDAL's overview rule.** `geotiff.Reader` and the zarr-python group readers pick the overview (or
  multiscale level) the same way GDAL does, instead of the old 50% rule. With `bilinear`,
  `cubic`, ... they now read a finer overview and downsample it, instead of upsampling a coarser
  one. Set the threshold with `RIO_TILER_OVERVIEW_OVERSAMPLING_THRESHOLD`.
- **Non-blocking.** The async readers run warp, reproject and resize in a worker thread, so they
  don't block the event loop. The helper is public: `rio_tiler.utils.run_sync`.

Tiles from these readers are now much closer to tiles from `rio_tiler.io.Reader`.

### `ImageData` keeps the dataset transform

`ImageData.transform` is now an attribute, not a property computed from `bounds`. All readers
and `ImageData` methods pass the dataset's affine transform through, so rotated and sheared
datasets keep their georeferencing
([#993](https://github.com/cogeotiff/rio-tiler/issues/993)).

The async-geotiff, zarr-python and `GeoArrayReader` readers (and the experimental rasterio
reader below) now support rotated transforms. The new `rio_tiler.utils.window_from_bounds` is a
rotation-aware alternative to `rasterio.windows.from_bounds`.

### A rasterio reader without `WarpedVRT` (experimental)

`rio_tiler.experimental.rasterio.Reader` is a variant of `rio_tiler.io.Reader` that reads
native pixels with rasterio, then warps them with the same code as the async-geotiff reader:

```python
from rio_tiler.experimental.rasterio import Reader

with Reader("cog.tif") as src:
    img = src.tile(21, 12, 6)
```

[Read, then warp](../../experimental/rasterio.md) explains how it works and compares its output
with `rio_tiler.io.Reader`.

### Smaller changes

- New `get_minzoom()`/`get_maxzoom()` reader methods. `STACReader` and the zarr-python group
  readers can compute the zoom range of specific `assets`/`variables`. Reading the `minzoom`/`maxzoom`
  properties of single-dataset readers is deprecated.
- `Reader.tile()` emits a `ZoomOutsideNativeRangeWarning` when the zoom is below the dataset
  `minzoom`. These tiles can be slow to create.
- `rio_tiler.reader.read` doesn't read the dataset mask when the mask only comes from the nodata
  value.
- zarr-python Array readers' `tile()` accepts `resampling_method`.
- New `rio_tiler.utils.has_undefined_extent`.

---

## Fixes

- `tile()` raises `TileOutsideBounds`, instead of returning misplaced data, when the tile bounds
  can't be transformed to the dataset CRS (e.g. far outside a UTM zone).
- `ImageData.reproject` masks the output pixels the source doesn't cover.
- `median` and `percentile_*` statistics are correct with `float32` coverage arrays
  ([#1045](https://github.com/cogeotiff/rio-tiler/issues/1045)).
- Warping no longer raises `ZeroDivisionError` when the source contains a pole and the output
  CRS is geographic.
- `XarrayReader` handles integer arrays without nodata correctly: valid `255` values are no
  longer masked.
- `XarrayReader` returns the right transform for datasets with increasing Y coordinates.
- Rotated datasets: `part()`/`tile()` no longer raise `ZeroDivisionError` for 90° rotations, and
  `point()` raises `PointOutsideBounds` for a point inside the bounds but outside the array.
- zarr-python group readers can read a group that declares the `spatial` convention without
  `spatial:dimensions`.
- Resizing masks (`ImageData.resize`, `ImageData.create_from_list`, mosaic readers) uses less
  memory: masks are resized as `uint8` instead of `int64`.
- `rio_tiler.reader` multiplies `Affine` matrices with `@` instead of `*`.

---

## What's next

We will publish more pre-releases until the API is stable, then `10.0.0`. Your feedback decides
what changes before then. Please try the latest pre-release, read the
[migration guide](../../migrations/v10_migration.md), and
[open an issue](https://github.com/cogeotiff/rio-tiler/issues/new/choose) if something is wrong
or missing.

---

## Pre-releases

| Version | Date | Changes |
| --- | --- | --- |
| `10.0.0b6` | 2026-12-17 | [10.0.0b5...10.0.0b6](https://github.com/cogeotiff/rio-tiler/compare/10.0.0b5...10.0.0b6) |
| `10.0.0b5` | 2026-12-10 | [10.0.0b4...10.0.0b5](https://github.com/cogeotiff/rio-tiler/compare/10.0.0b4...10.0.0b5) |
| `10.0.0b4` | 2026-12-09 | [10.0.0b3...10.0.0b4](https://github.com/cogeotiff/rio-tiler/compare/10.0.0b3...10.0.0b4) |
| `10.0.0b3` | 2026-12-07 | [10.0.0b2...10.0.0b3](https://github.com/cogeotiff/rio-tiler/compare/10.0.0b2...10.0.0b3) |
| `10.0.0b2` | 2026-12-07 | [10.0.0b1...10.0.0b2](https://github.com/cogeotiff/rio-tiler/compare/10.0.0b1...10.0.0b2) |
| `10.0.0b1` | 2026-12-02 | [10.0.0a1...10.0.0b1](https://github.com/cogeotiff/rio-tiler/compare/10.0.0a1...10.0.0b1) |
| `10.0.0a1` | 2026-11-27 | [9.4.13...10.0.0a1](https://github.com/cogeotiff/rio-tiler/compare/9.4.13...10.0.0a1) |

## Post updates

- **2026-12-10** (`10.0.0b5`): X/Y dimension handling fixes in `XarrayReader` and `GeoArrayReader` and sharable Zarr types/models definitions.
- **2026-12-09** (`10.0.0b4`): added the `get_minzoom()`/`get_maxzoom()` reader methods and the
  `minzoom`/`maxzoom` properties deprecation.
- **2026-12-07** (`10.0.0b3`): added the `Affine` multiplication fix in `rio_tiler.reader`.
- **2026-12-07** (`10.0.0b2`): added zarr-coords `array` coordinates and per-variable `sel` in
  the zarr-python group readers. The `ArrayReader.coordinate_values` property added in
  `10.0.0b1` was removed. Added the `RIO_TILER_MAX_ARRAY_SIZE` memory limit and the mask
  resizing memory fix.
- **2026-12-04** (`10.0.0b2`): added the `ImageData.transform` attribute, read-only
  `ImageData`/`PointData` georeferencing, rotated transforms support and `window_from_bounds`.
- **2026-12-02** (`10.0.0b1`): the post now covers every pre-release, not only `10.0.0a1`.
  Added the removed deprecated APIs (`MultiBandReader`, `ZarrReader`, `lastbandhight`,
  `chunk_size`), the `asset_indexes` change, `IndexError` for out-of-range band indexes, and
  the `XarrayReader` integer nodata fix.
- **2026-11-27** (`10.0.0a1`): first version of the post.
