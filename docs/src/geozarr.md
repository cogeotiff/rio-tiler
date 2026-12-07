
Asynchronous rio-tiler readers built on top [`zarr-python`](https://zarr.readthedocs.io/) that can read zarr groups or arrays.

Required dependencies:

- `zarr>=3.0`
- `obstore` 
- `isochron`

You can install the dependencies with `python -m pip install "rio-tiler[zarr]"`.

## Mini Spec

### Arrays 

If not provided as attribute, the `AsyncArrayReader`/`ArrayReader` will require some zarr-metadata/conventions:

- `dimension_names` MUST be set in the zarr metadata 

- `zarr_conventions`:
    - **spatial**
        - `spatial:dimensions` MUST be defined (as per the spatial specification)
        - `spatial:transform` MUST be defined

    - **proj**
        - one of `proj:code, proj:wkt2, proj:projjson` MUST be defined (as per the spatial specification)

    - **coords** (Optional)
        - `coords:coordinates`: CAN be defined to indicate the non-spatial coordinates names (band-descriptions)

Example: 

```python
    store = zarr.storage.MemoryStore()

    spatial_conventions = {
        "schema_url": "https://raw.githubusercontent.com/zarr-conventions/spatial/refs/tags/v1/schema.json",
        "spec_url": "https://github.com/zarr-conventions/spatial/blob/v1/README.md",
        "uuid": "689b58e2-cf7b-45e0-9fff-9cfc0883d6b4",
        "name": "spatial:",
        "description": "Spatial coordinate information",
    }
    proj_conventions = {
        "schema_url": "https://raw.githubusercontent.com/zarr-experimental/geo-proj/refs/tags/v1/schema.json",
        "spec_url": "https://github.com/zarr-experimental/geo-proj/blob/v1/README.md",
        "uuid": "f17cb550-5864-4468-aeb7-f3180cfb622f",
        "name": "proj:",
        "description": "Coordinate reference system information for geospatial data",
    }
    multiscale_conventions = {
        "schema_url": "https://raw.githubusercontent.com/zarr-conventions/multiscales/refs/tags/v1/schema.json",
        "spec_url": "https://github.com/zarr-conventions/multiscales/blob/v1/README.md",
        "uuid": "d35379db-88df-4056-af3a-620245f8e347",
        "name": "multiscales",
        "description": "Multiscale layout of zarr datasets",
    }
    coordinates_conventions = {
        "schema_url": "https://raw.githubusercontent.com/zarr-conventions/coords/refs/tags/v1/schema.json",
        "spec_url": "https://github.com/zarr-conventions/coords/blob/v1/README.md",
        "uuid": "6ca4454a-658a-4348-a667-b39ced0e58cb",
        "name": "coords",
        "description": "Domain-agnostic mapping between Zarr array index space and coordinate space.",
    }

    attributes = {}
    attributes["zarr_conventions"] = [
        spatial_conventions,
        proj_conventions,
        coordinates_conventions,
    ]

    # add spatial and projection metadata
    attributes.update(
        {
            "spatial:dimensions": ["lat", "lon"],
            "spatial:transform": list(
                Affine.translation(500000, 4000100) @ Affine.scale(0.5, -1)
            ),
            "spatial:bbox": [500000.0, 4000000.0, 500100.0, 4000100.0],
            "proj:code": "EPSG:32618",
        }
    )

    # add coordinates metadata
    attributes["coords:coordinates"] = {
        "lat": {"type": "reference", "convention": "spatial"},
        "time": {"type": "inline", "values": ["t1", "t2", "t3"]},
        "lon": {"type": "reference", "convention": "spatial"},
    }
    arr_sync = zarr.create(
        store=store,
        shape=(100, 3, 200),
        chunks=(50, 1, 50),
        dtype="float32",
        fill_value=-9999.0,
        dimension_names=("lat", "time", "lon"),
        attributes=attributes,
    )
```

### Groups

Variables discovery:

- If the opened group has valid arrays, they are the variables and the children groups are NOT scanned
- If the opened group is a **multiscales** group, its children groups (resolution levels) are NOT scanned
- Otherwise, the children groups are scanned (up to `RIO_TILER_ZARR_MAX_CHILDREN_DEPTH` levels, default to `10`, `-1` for no limit). The resolution level groups of a multiscales child group are not scanned.
- A `UserWarning` is emitted when the opened group has no valid arrays but has invalid ones, or is a multiscales group

An array is a valid variable if:

- it has 2 dimensions or more

- `dimension_names` MUST be set in the zarr metadata

- **proj**: one of `proj:code, proj:wkt2, proj:projjson` MUST be defined, at the array or group level (with the `proj` convention)

- **spatial**:
    
    - `spatial:dimensions` MUST be defined at the array, multiscales layout or group level. Both dimensions MUST be in the array `dimension_names`
    - `spatial:transform` MUST be defined:
        - non-multiscales groups: at the array or group level (with the `spatial` convention)
        - multiscales groups: at the array (no convention required) or multiscales layout level

- **coords** (Optional): `coords:coordinates` CAN be defined at the array or group level (with the `coords` convention) to describe the non-spatial dimensions. Supported coordinate types are `inline`, `interval` and `array` (see [Coordinate arrays](#coordinate-arrays)). Auxiliary coordinates (`indexed_by`) are not supported

For **multiscales** groups:

- arrays with the same name in each resolution level are aggregated as one variable
- the layouts are assumed to be ordered from the highest (`layout[0]`) to the lowest (`layout[-1]`) resolution
- for `part()` and `preview()`, the resolution level is selected from the output resolution with GDAL's overview rule (same as `rio_tiler.io.Reader`): the lowest resolution level whose resolution is finer than `output resolution × threshold`, with a threshold of `1.2` for `nearest` and `1.0` for other `resampling_method` values (set it with `RIO_TILER_OVERVIEW_OVERSAMPLING_THRESHOLD`, which defaults to GDAL's `GDAL_OVERVIEW_OVERSAMPLING_THRESHOLD` when defined)

The readers' `bounds`, `crs` and `zoom levels` are derived from the opened group metadata (`spatial:bbox`, or `spatial:shape` and `spatial:transform`, at the group or first multiscales layout level). They require both `spatial` and `proj` conventions at the group level, otherwise they default to `EPSG:4326` and `(-180, -90, 180, 90)`.

## Readers

### AsyncArrayReader

```python
from affine import Affine
from obstore.store import S3Store
import zarr
from zarr.storage import ObjectStore
from rasterio.crs import CRS
from rio_tiler.io.zarr import AsyncArrayReader

# Create Obstore Store
store = S3Store("mur-sst/zarr-v1", skip_signature=True, region="us-west-2")
zarr_store = ObjectStore(store=store, read_only=True)

# Get Group and Array
group = await zarr.api.asynchronous.open_group(store=zarr_store, mode="r")

# List Arrays
async for key in group.keys():
    print(key)

>> analysed_sst
analysis_error
lat
lon
mask
sea_ice_fraction
time

# Fetch time coordinate values (used for `sel`)
time = await group.getitem("time")
time_arrray = await time.getitem(slice(None))

# Fetch Lon/Lat coordinates
lon = await group.getitem("lon")
lon_arrray = await lon.get_coordinate_selection([0, -1])

lat = await group.getitem("lat")
lat_arrray = await lat.get_coordinate_selection([0, -1])

# Get Min/Max Coordinates
xmin, xmax = lon_arrray[0], lon_arrray[-1]
ymin, ymax = lat_arrray[0], lat_arrray[-1]

# Calculate resolution
xres = (xmax - xmin) / lon.shape[0]
yres = (ymax - ymin) / lat.shape[0]

# Adjust coordinates to match pixel edges
xmin = xmin - xres
ymax = ymax + yres

# Select an array ("analysed_sst")
array = await group.getitem("analysed_sst")

ds = AsyncArrayReader(
    input=array,
    # The `analysed_sst` array doesn't have any zarr-convention
    # so we pass the information via the attributes
    crs=CRS.from_epsg(4326),
    transform=Affine.translation(xmin, ymax) @ Affine.scale(xres, -yres),
    dimensions=["time", "lat", "lon"],
    spatial_dims=["lat", "lon"],
    coordinates={
        "time": {"type": "inline", "values": time_arrray.tolist()},
    },
)
# Select one time step using the `time` coordinate values (exact match)
img = await ds.tile(9, 10, 5, sel=[{"dimension": "time", "values": time_arrray[9]}])
print(img.array.shape)
>> (1, 256, 256)

# Select the closest time step
img = await ds.tile(
    9, 10, 5, sel=[{"dimension": "time", "values": time_arrray[9] + 1, "method": "nearest"}]
)
```

#### Selection on non-spatial dimensions

`AsyncArrayReader` and `ArrayReader` methods accept a `sel` option which mimics
[`xarray.DataArray.sel`](https://docs.xarray.dev/en/stable/generated/xarray.DataArray.sel.html)
for the non-spatial dimensions:

- `sel`: list of `Selector` (`{"dimension": str, "values": Any, "method": str | None}`), one per non-spatial dimension
- `values` can be a scalar (the dimension is dropped), a list of values or a `slice` (inclusive bounds)
- `method` (per dimension): `None` (exact match, default), `nearest`, `pad`/`ffill` or `backfill`/`bfill`
- Values are matched against the `coordinates` (inline, interval or array). When a dimension has no coordinates, the positions (`0, 1, ..., n - 1`) are used for selection and the values are labelled `{dimension}{position + 1}` (e.g `time1`).
- Temporal coordinates accept ISO 8601 strings (e.g `"2025-01-01"`, `"2025-01-01T00:00:00Z"`)

Unselected non-spatial dimensions are kept, so the output `ImageData` can be N-D, with shape `(*non-spatial dimensions, height, width)`.

```python
ds = AsyncArrayReader(
    input=array,  # dimensions: ["time", "z", "y", "x"]
    coordinates={
        "time": {"type": "inline", "values": ["2025-01-01T00:00:00Z", "2025-02-01T00:00:00Z"]},
        "z": {"type": "interval", "start": 0, "end": 300, "step": 100},
    },
)

img = await ds.preview(
    sel=[
        {"dimension": "time", "values": "2025-01-15", "method": "nearest"},
        {"dimension": "z", "values": 120, "method": "nearest"},
    ]
)
print(img.array.shape, img.metadata)
>> (1, 1024, 1024) {'selected': {'time': ['2025-01-01T00:00:00Z'], 'z': [100]}}

img = await ds.preview(sel=[{"dimension": "z", "values": [0, 100]}])
print(img.array.shape, img.band_descriptions)
>> (2, 2, 1024, 1024) {'time': ['2025-01-01T00:00:00Z', '2025-02-01T00:00:00Z'], 'z': ['0', '100']}
```

!!! note

    N-D `ImageData` (more than 3 dimensions) have per-dimension `band_descriptions` and `band_names` (`dict`). Expressions, colormaps, statistics and image rendering (except `NPY`/`NPZ`) are only supported for 3D data, so use `sel` to reduce the data to a single non-spatial dimension first.

#### Coordinate arrays

Instead of embedding the values in the metadata, a non-spatial dimension can point to a 1D array, stored in the same Zarr store, holding its coordinate values (`coords` zarr-convention `type: "array"`):

```python
ds = AsyncArrayReader(
    input=array,  # `analysed_sst` (dimensions: ["time", "lat", "lon"])
    crs=CRS.from_epsg(4326),
    transform=Affine.translation(xmin, ymax) @ Affine.scale(xres, -yres),
    dimensions=["time", "lat", "lon"],
    spatial_dims=["lat", "lon"],
    coordinates={
        # path relative to the `analysed_sst` array (sibling `time` array)
        "time": {"type": "array", "path": "../time"},
    },
)

# Same selection as with `inline` coordinates
img = await ds.tile(9, 10, 5, sel=[{"dimension": "time", "values": time_arrray[9]}])
```

- `path` is relative to the node declaring the coordinates: the array (e.g `../time` for a sibling array) or, for the group readers, the group (e.g `time` for an array in the group). Paths starting with `/` are relative to the store root.
- The coordinate array MUST be 1D and match the dimension size, otherwise the positions are used (with a warning).
- Coordinate arrays are fetched on the first read (or `info(with_coordinates=True)`) and cached by the reader instance.
- Temporal values (`datetime64`) are returned as ISO 8601 labels. Numeric values (e.g CF time `days since ...`) are used as stored.
- Only the non-spatial dimensions are resolved: `array` coordinates for the spatial dimensions and auxiliary coordinates (`indexed_by`) are ignored.

## AsyncGroupReader

The group readers list as `variables` the arrays (2D or more) found in the groups with Geo/Spatial conventions. 

Each variable is described by:

- `name`: the array name
- `group`: the group path (`None` for the opened group)
- `long_name`: the variable identifier (`{group}:{name}`), to use in the `variables` option
- `dimensions`: the array dimensions (e.g `('time', 'y', 'x')`). For multiscale groups, all the resolution levels are assumed to have the same dimensions
- `selectable_dimensions`: the non-spatial dimensions and their coordinates (`{dimension: {...}}`, `coords` zarr-convention `inline`, `interval` or `array`), describing the values available for the `sel` option. `array` coordinates are not fetched and keep their `path` (made absolute, e.g `/group/time`, when declared at the group level). Dimensions without coordinates get a position based interval (`{"type": "interval", "start": 0, "end": size - 1, "step": 1}`). Empty for 2D arrays
- `multiscale`: whether the group follows the multiscales convention

#### Open Top level group in the Zarr store

```python
from obstore.store import HTTPStore
import zarr
from zarr.storage import ObjectStore

from rio_tiler.io.zarr import AsyncGroupReader

from matplotlib.pyplot import imshow

# Create Obstore Store
store = HTTPStore("https://titiler-benchmark-public.s3.us-east-1.amazonaws.com/geozarrs/S2C_MSIL2A_20260810T125031_N0512_R095_T26SMJ_20260810T155917.zarr")
zarr_store = ObjectStore(store=store, read_only=True)
geozarr = await zarr.api.asynchronous.open_group(store=zarr_store, mode="r")

# Initiate the reader
reader = AsyncGroupReader(geozarr)

print(reader.bounds)
# the top level zarr store doesn't have spatial:bbox attributes
>> (-180, -90, 180, 90)

# List available variables (arrays with group or array Geo/Spatial conventions)
variables = await reader.list_variables()
print(variables)
>>> [
    {'name': 'b02', 'group': 'measurements/reflectance', 'long_name': 'measurements/reflectance:b02', 'dimensions': ('y', 'x'), 'selectable_dimensions': {}, 'multiscale': True}, 
    {'name': 'b03', 'group': 'measurements/reflectance', 'long_name': 'measurements/reflectance:b03', 'dimensions': ('y', 'x'), 'selectable_dimensions': {}, 'multiscale': True}, 
    ... 
    {'name': 'aot', 'group': 'quality/atmosphere/r10m', 'long_name': 'quality/atmosphere/r10m:aot', 'dimensions': ('y', 'x'), 'selectable_dimensions': {}, 'multiscale': False}, 
    {'name': 'wvp', 'group': 'quality/atmosphere/r10m', 'long_name': 'quality/atmosphere/r10m:wvp', 'dimensions': ('y', 'x'), 'selectable_dimensions': {}, 'multiscale': False}, 
    ...
    {'name': 'snw', 'group': 'quality/probability/r20m', 'long_name': 'quality/probability/r20m:snw', 'dimensions': ('y', 'x'), 'selectable_dimensions': {}, 'multiscale': False}
]

await reader.get_group_metadata("measurements/reflectance")
>> {'crs': CRS.from_epsg(32626),
 'bbox': [399965.0, 4290245.0, 509755.0, 4400035.0],
 'transform': None,
 'multiscale': True,
 'arrays': {'b02': [{'array': <AsyncArray object_store://HTTPStore("https://titiler-benchmark-public.s3.us-east-1.amazonaws.com/geozarrs/S2C_MSIL2A_20260810T125031_N0512_R095_T26SMJ_20260810T155917.zarr")/measurements/reflectance/r10m/b02 shape=(10980, 10980) dtype=float32>,
    'crs': CRS.from_epsg(32626),
    'height': 10980,
    'width': 10980,
    'transform': Affine(10.0, 0.0, 399965.0,
           0.0, -10.0, 4400035.0),
    'dimensions': ('y', 'x'),
    'spatial_dims': ['y', 'x'],
    'coordinates': None},
   ...,
   {'array': <AsyncArray object_store://HTTPStore("https://titiler-benchmark-public.s3.us-east-1.amazonaws.com/geozarrs/S2C_MSIL2A_20260810T125031_N0512_R095_T26SMJ_20260810T155917.zarr")/measurements/reflectance/r720m/b09 shape=(152, 152) dtype=float32>,
    'crs': CRS.from_epsg(32626),
    'height': 152,
    'width': 152,
    'transform': Affine(720.0, 0.0, 400320.0,
           0.0, -720.0, 4399680.0),
    'dimensions': ('y', 'x'),
    'spatial_dims': ['y', 'x'],
    'coordinates': None}]}}

# Get the preview for a specific variable
img = await reader.preview(variables=["measurements/reflectance:b02"], max_size=64)
print(img.dimensions)
print(img.band_names)
print(img.band_descriptions)

# single variable: data is returned as is (no `variables` dimension)
>> ['b', 'y', 'x']
['b1']
['b1']


# Get Bounds for a specific set of variables (The root store can have multiple spatial extents)
bounds = await reader.get_bounds(variables=["measurements/reflectance:b02"], crs="EPSG:4326")

# Get Minzoom for a specific set of variables (The root store doesn't have transform/shape)
minzoom = await reader.get_minzoom(variables=["measurements/reflectance:b02"])

# Get Time image
tile = reader.tms.tile(bounds[0], bounds[1], minzoom)
img = await reader.tile(tile.x, tile.y, tile.z, variables=("measurements/reflectance:b04", "measurements/reflectance:b03", "measurements/reflectance:b02"))
print(img.dimensions)
print(img.band_names)
print(img.band_descriptions)

>> ['variables', 'y', 'x']
['variables1', 'variables2', 'variables3']
['measurements/reflectance:b04', 'measurements/reflectance:b03', 'measurements/reflectance:b02']
```

#### Open a specific Zarr Group

```python
from obstore.store import HTTPStore
import zarr
from zarr.storage import ObjectStore

from rio_tiler.io.zarr import AsyncGroupReader

from matplotlib.pyplot import imshow

# Create Obstore Store
store = HTTPStore("https://titiler-benchmark-public.s3.us-east-1.amazonaws.com/geozarrs/S2C_MSIL2A_20260810T125031_N0512_R095_T26SMJ_20260810T155917.zarr/measurements/reflectance")
zarr_store = ObjectStore(store=store, read_only=True)
geozarr = await zarr.api.asynchronous.open_group(store=zarr_store, mode="r")

# Initiate the reader
reader = AsyncGroupReader(geozarr)

# The `/measurements/reflectance` group has spatial/geo conventions
print(reader.bounds)
>> (399965.0, 4290245.0, 509755.0, 4400035.0)

print(reader.crs)
>> CRS.from_epsg(32626)

# List available variables (arrays with group or array Geo/Spatial conventions)
variables = await reader.list_variables()
print([b["name"] for b in variables])
>>> ['b01', 'b02', 'b03', 'b04', 'b05', 'b06', 'b07', 'b08', 'b09', 'b11', 'b12', 'b8a']

# Get the preview for a specific variable
img = await reader.preview(variables=["b02"], max_size=128)

bounds = reader.get_geographic_bounds("epsg:4326")
# Get Time image
tile = reader.tms.tile(bounds[0], bounds[1], reader.minzoom)
img = await reader.tile(tile.x, tile.y, tile.z, variables=("b04", "b03", "b02"))

print(img.dimensions)
print(img.band_names)
print(img.band_descriptions)

>> ['variables', 'y', 'x']
['variables1', 'variables2', 'variables3']
['b04', 'b03', 'b02']
```

#### Variables stacking

`AsyncGroupReader` and `GroupReader` read each variable independently and stack them along a new leading `variables` dimension (using `ImageData.create_from_list(..., stack_on_dim="variables")`):

- when all the variables are 2D (`(y, x)`, or reduced to 2D with a scalar `sel`), the output is 3D with dimensions `["variables", y, x]`
- otherwise the output is N-D with dimensions `["variables", *non-spatial dimensions, y, x]` (all the variables must have the same non-spatial dimensions and shapes)
- when only one variable is requested, its data is returned as is (no `variables` dimension), with its own `dimensions`, `band_names` and `band_descriptions`

The variable names are stored in `band_descriptions` (the `variables` entry for N-D data) while `band_names` are `variables1, variables2, ...`, which are the names to use in `expression` or to access `statistics()` results.

```python
img = await reader.tile(tile.x, tile.y, tile.z, variables=("b04", "b03", "b02"))
print(img.dimensions)
>> ['variables', 'y', 'x']

print(img.band_names, img.band_descriptions)
>> ['variables1', 'variables2', 'variables3'] ['b04', 'b03', 'b02']

# Normalized difference between b08 and b04
img = await reader.tile(
    tile.x,
    tile.y,
    tile.z,
    variables=("b08", "b04"),
    expression="(variables1-variables2)/(variables1+variables2)",
)
```

With variables having non-spatial dimensions (e.g `time`), the output is N-D:

```python
img = await reader.preview(variables=["data:a", "data:b"])  # dimensions: ["time", "z", "y", "x"]
print(img.dimensions, img.array.shape)
>> ['variables', 'time', 'z', 'y', 'x'] (2, 2, 3, 1024, 1024)

print(img.band_descriptions)
>> {'variables': ['data:a', 'data:b'], 'time': [...], 'z': [...]}
```

#### Per-variable selection

The `variables` option also accepts `{"name": str, "sel": [...]}` dicts (`VariableWithOptions`) to apply a different `sel` to each variable (e.g to compare two time steps). A variable's `sel` **replaces** the method's `sel` for this variable (the selectors are not merged), while variables passed as `str` use the method's `sel`.

```python
img = await reader.preview(
    variables=[
        {
            "name": "data:a",
            "sel": [
                {"dimension": "time", "values": "2025-01-01"},
                {"dimension": "z", "values": 10},
            ],
        },
        "data:b",  # uses the method's `sel`
    ],
    sel=[
        {"dimension": "time", "values": "2025-02-01"},
        {"dimension": "z", "values": 10},
    ],
)
print(img.dimensions, img.array.shape)
>> ['variables', 'y', 'x'] (2, 1024, 1024)

print(img.band_names, img.band_descriptions)
>> ['variables1', 'variables2'] ['data:a', 'data:b']
```

!!! note

    The variables are stacked after selection, so they must still have the same non-spatial dimensions and shapes.

#### Reduce non-spatial dimensions

Group readers' methods (`tile`, `part`, `preview`, `point`, `feature` and `statistics`) accept a `reduce` option: a list of `(dimension, function)` tuples applied, in order, after the variables are stacked (and before `expression`). The function is called as `func(array, axis=axis)` (e.g `numpy.ma.mean`).

```python
import numpy

img = await reader.preview(
    variables=["data:a", "data:b"],
    reduce=[("time", numpy.ma.mean), ("z", numpy.ma.max)],
)
print(img.dimensions, img.array.shape)
>> ['variables', 'y', 'x'] (2, 1024, 1024)

print(img.metadata)
>> {'reduced': ['time', 'z']}
```

!!! note

    `reduce` can be used to get 3D outputs from N-D variables, which is required for expression, colormap, statistics and image rendering.
