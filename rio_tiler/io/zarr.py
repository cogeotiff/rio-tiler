"""rio_tiler.io.zarr reader: rio-tiler Async reader built on top of zarr-python."""

from __future__ import annotations

import asyncio
import datetime
import math
import os
import posixpath
import warnings
from collections.abc import Callable, Sequence
from functools import cached_property
from threading import Condition
from typing import Any, TypedDict, cast

import attr
import numpy
from affine import Affine
from cachetools import LRUCache, TTLCache, cached
from morecantile import Tile, TileMatrixSet
from rasterio.crs import CRS
from rasterio.features import bounds as featureBounds
from rasterio.features import rasterize
from rasterio.transform import array_bounds, from_bounds, rowcol
from rasterio.warp import calculate_default_transform
from rasterio.warp import transform as transform_coords
from rasterio.warp import transform_bounds, transform_geom
from rasterio.windows import Window

from rio_tiler._warp import get_overview_level, warp
from rio_tiler.constants import MAX_ARRAY_SIZE, WEB_MERCATOR_TMS, WGS84_CRS
from rio_tiler.errors import (
    InvalidBounds,
    MaxArraySizeError,
    MissingCRS,
    PointOutsideBounds,
    TileOutsideBounds,
)
from rio_tiler.io import AsyncBaseReader, BaseReader
from rio_tiler.io.base import SpatialMixin
from rio_tiler.models import BandStatistics, GeoZarrInfo, ImageData, Info, PointData
from rio_tiler.types import (
    BBox,
    NoData,
    ReduceOps,
    RIOResampling,
    Selector,
    SelMethod,
    VariableType,
    WarpResampling,
)
from rio_tiler.utils import (
    CRS_to_uri,
    _get_width_height,
    _validate_shape_input,
    cast_to_sequence,
    estimate_output,
    has_width_or_height,
    output_size,
    run_sync,
    window_from_bounds,
)

try:
    import zarr
    from async_lru import alru_cache
    from isochron import (
        UTC,
        Duration,
        ISO8601Error,
        format_datetime,
        parse_date,
        parse_datetime,
        parse_duration,
    )
    from zarr.storage import StorePath
except ImportError as e:  # pragma: nocover
    raise ImportError(
        "`rio_tiler.io.zarr` requires optional dependencies, "
        'install them with `python -m pip install "rio-tiler[zarr]"`'
    ) from e

ZARR_MAX_CHILDREN_DEPTH: int = int(
    os.environ.get("RIO_TILER_ZARR_MAX_CHILDREN_DEPTH", 10)
)
"""The maximum number of levels of the hierarchy to include within one Zarr Store. Set
``RIO_TILER_ZARR_MAX_CHILDREN_DEPTH=-1`` to include all nodes, and some positive integer
to consider children within that many levels of the root Group."""

ZARR_METADATA_CACHE_MAXSIZE: int = int(
    os.environ.get("RIO_TILER_ZARR_METADATA_CACHE_MAXSIZE", 512)
)
"""Maximum number of Zarr groups metadata to keep in cache (shared by all Group readers)."""

ZARR_METADATA_CACHE_TTL: int = int(
    os.environ.get("RIO_TILER_ZARR_METADATA_CACHE_TTL", 300)
)
"""Time (in seconds) a Zarr group metadata stays in cache. Set ``0`` to disable expiration."""


MULTISCALE_CONVENTION_UUID = "d35379db-88df-4056-af3a-620245f8e347"
SPATIAL_CONVENTION_UUID = "689b58e2-cf7b-45e0-9fff-9cfc0883d6b4"
PROJ_CONVENTION_UUID = "f17cb550-5864-4468-aeb7-f3180cfb622f"
COORDS_CONVENTION_UUID = "6ca4454a-658a-4348-a667-b39ced0e58cb"


def find_convention(conventions: list[dict], uuid: str) -> bool:
    """Check if a specific convention is present in the list of conventions."""
    return next(
        (True for c in conventions if c["uuid"] == uuid),
        False,
    )


def _get_proj_crs(attributes: dict) -> CRS:
    """Get CRS defined by PROJ conventions."""
    proj_string = next(
        (
            attributes.get(key)
            for key in ["proj:code", "proj:wkt2", "proj:projjson"]
            if key in attributes
        ),
        None,
    )
    if proj_string is None:
        # NOTE: At least one of `proj:code`, `proj:wkt2`, or `proj:projjson` MUST be provided
        # ref: https://github.com/zarr-conventions/proj#properties
        raise MissingCRS(
            "`proj` convention declared but no `proj:code`, `proj:wkt2` or `proj:projjson` found."
        )

    return CRS.from_user_input(proj_string)


def _get_transform(attributes: dict) -> Affine | None:
    """Get Affine transform defined by SPATIAL conventions."""
    transform_type = attributes.get("spatial:transform_type") or "affine"
    # NOTE: copy so we never modify the zarr attributes in place
    tr = list(attributes.get("spatial:transform") or [])
    if transform_type == "affine" and tr:
        if attributes.get("spatial:registration", "pixel") == "node":
            # NOTE: If the registration is "node", we need to adjust the transform to
            # account for the fact that the coordinates refer to the center of the pixel rather than the edge.
            # ref: https://github.com/zarr-conventions/spatial#coordinate-convention
            tr[2] -= (tr[0] + tr[1]) / 2
            tr[5] -= (tr[3] + tr[4]) / 2

        return Affine(*tr)

    return None


def _get_slices(
    window: Window,
    height: int,
    width: int,
    pad: int = 0,
) -> tuple[slice, slice]:
    """Get the Y/X slices covering a pixel window, clamped to the array bounds.

    Args:
        window (rasterio.windows.Window): Pixel window (can be fractional and/or outside the array).
        height (int): Array height.
        width (int): Array width.
        pad (int, optional): Number of pixels to add on each side of the window
            (e.g. for resampling kernels needing neighbouring pixels). Defaults to `0`.

    Returns:
        tuple[slice, slice]: Y (rows) and X (columns) slices.

    Raises:
        InvalidBounds: If the window does not intersect the array.

    """
    # NOTE: round to avoid floating point noise (e.g `256.0000000001`)
    # adding a pixel (and potentially a chunk) to the read
    row_start = math.floor(round(window.row_off, 6))
    col_start = math.floor(round(window.col_off, 6))
    row_stop = math.ceil(round(window.row_off + window.height, 6))
    col_stop = math.ceil(round(window.col_off + window.width, 6))

    # NOTE: check intersection on the un-padded window
    if max(0, row_start) >= min(height, row_stop) or max(0, col_start) >= min(
        width, col_stop
    ):
        raise InvalidBounds("Input BBOX and dataset bounds do not intersect")

    return (
        slice(max(0, row_start - pad), min(height, row_stop + pad)),
        slice(max(0, col_start - pad), min(width, col_stop + pad)),
    )


# Coordinate values (used for selection) and labels getter for each non-spatial dimension
CoordinatesValues = dict[str, tuple[numpy.ndarray, Callable[[numpy.ndarray], list[Any]]]]


def _to_datetime64(value: Any) -> numpy.datetime64:
    """Convert a datetime-like value (ISO 8601 string, date, datetime) to a UTC naive `datetime64[ns]`."""
    if isinstance(value, numpy.datetime64):
        return value.astype("datetime64[ns]")

    if isinstance(value, str):
        try:
            value = parse_datetime(value)
        except ISO8601Error:
            value = parse_date(value)

    if isinstance(value, datetime.datetime):
        if value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)

    elif isinstance(value, datetime.date):
        value = datetime.datetime.combine(value, datetime.time())

    else:
        raise ValueError(f"Cannot convert {value!r} to datetime")

    return numpy.datetime64(value, "ns")


def _get_coordinate_values(coordinates: dict) -> numpy.ndarray | None:
    """Return coordinate values from coordinates convention.

    Supports for 2 types:
    - Inline coordinate values — short value vectors embedded directly in the metadata
        (for example, a 4-band spectral axis where allocating a separate array would be wasteful).
    - Implicit regularly spaced values — a compact start / end / step descriptor for axes that are uniformly spaced,
        covering both numeric domains (angles, distances, frequencies, levels) and ISO 8601 time intervals, without enumerating every value.

    Returns:
        numpy.ndarray: numeric, `datetime64[ns]` (temporal) or string values.

    """
    if coordinates["type"] == "interval":
        step: str | int | float = coordinates["step"]
        # Handle numeric interval
        if isinstance(step, (int, float)):
            start: int | float = coordinates["start"]
            stop: int | float = coordinates["end"]
            size = int(round((stop - start) / step)) + 1
            return start + numpy.arange(size) * step

        # Handle ISO 8601 (temporal) interval
        elif isinstance(step, str):
            start_datetime = parse_datetime(coordinates["start"])
            stop_datetime = parse_datetime(coordinates["end"])
            step_duration = parse_duration(step)
            if not isinstance(step_duration, Duration):
                # NOTE: fixed length step (e.g `PT1H`, `P1D`), vectorized
                size = ((stop_datetime - start_datetime) // step_duration) + 1
                step64 = numpy.timedelta64(step_duration).astype("timedelta64[ns]")
                return _to_datetime64(start_datetime) + numpy.arange(size) * step64

            # NOTE: calendar step (e.g `P1M`, `P1Y`) have variable length
            size = (stop_datetime - start_datetime) // step_duration.to_timedelta(
                start_datetime
            ) + 1
            return numpy.array(
                [
                    _to_datetime64(start_datetime + i * step_duration)  # type: ignore
                    for i in range(size)
                ],
                dtype="datetime64[ns]",
            )

    elif coordinates["type"] == "inline":
        values = numpy.asarray(coordinates["values"])
        if values.dtype.kind in "iuf":
            return values

        # Temporal inline values (ISO 8601 strings)
        try:
            return numpy.array(
                [_to_datetime64(v) for v in values.tolist()], dtype="datetime64[ns]"
            )
        except (ISO8601Error, ValueError, TypeError):
            return values.astype(str)

    else:
        warnings.warn(f"Unsupported coordinate type '{coordinates['type']}'", UserWarning)

    return None


def _format_coordinate_values(values: numpy.ndarray) -> list[Any]:
    """Convert coordinate values to JSON friendly labels (ISO 8601 string for temporal values)."""
    if values.dtype.kind == "M":
        return [
            format_datetime(v.astype("datetime64[us]").item().replace(tzinfo=UTC))
            for v in values
        ]

    return values.tolist()


def _coerce_label(label: Any, values: numpy.ndarray) -> Any:
    """Cast a selection label to the coordinate values type."""
    kind = values.dtype.kind
    if kind == "M":
        return _to_datetime64(label)

    if kind in "iuf":
        return float(label) if isinstance(label, str) else label

    return str(label)


def _sel_label(
    values: numpy.ndarray,
    label: Any,
    method: SelMethod | None = None,
    dim: str = "",
) -> int:
    """Return the position of one label in the coordinate values."""
    label = _coerce_label(label, values)

    if method is None:
        idx = numpy.nonzero(values == label)[0]
        if not idx.size:
            raise KeyError(f"'{label}' not found in '{dim}' coordinates")

        return int(idx[0])

    if values.dtype.kind not in "iufM":
        raise ValueError(
            f"Selection method '{method}' is not supported for non-numeric '{dim}' coordinates"
        )

    order = numpy.argsort(values, kind="stable")
    sorted_values = values[order]
    size = len(sorted_values)

    if method in ["pad", "ffill"]:
        ix = int(numpy.searchsorted(sorted_values, label, side="right")) - 1
        if ix < 0:
            raise KeyError(f"No '{dim}' coordinate value before '{label}'")

    elif method in ["backfill", "bfill"]:
        ix = int(numpy.searchsorted(sorted_values, label, side="left"))
        if ix >= size:
            raise KeyError(f"No '{dim}' coordinate value after '{label}'")

    elif method == "nearest":
        right = min(int(numpy.searchsorted(sorted_values, label, side="left")), size - 1)
        left = max(right - 1, 0)
        # NOTE: like pandas, ties are resolved using the larger value
        ix = (
            left
            if abs(sorted_values[left] - label) < abs(sorted_values[right] - label)
            else right
        )

    else:
        raise ValueError(f"Invalid selection method '{method}'")

    return int(order[ix])


def _sel_indexer(
    values: numpy.ndarray,
    selector: Any,
    method: SelMethod | None = None,
    dim: str = "",
) -> int | numpy.ndarray | slice:
    """Convert a label-based selector to a positional indexer (like `xarray.DataArray.sel`).

    Args:
        values (numpy.ndarray): coordinate values.
        selector (Any): scalar label, sequence of labels or slice of labels (inclusive bounds).
        method (str, optional): method to use for inexact matches (nearest, pad/ffill, backfill/bfill).
        dim (str, optional): dimension name (for error messages).

    Returns:
        int, numpy.ndarray or slice: positional indexer.

    """
    if isinstance(selector, slice):
        if selector.step is not None:
            raise ValueError("Slice step is not supported for label based selection")

        increasing = bool(numpy.all(values[1:] >= values[:-1]))
        decreasing = bool(numpy.all(values[1:] <= values[:-1]))
        if not (increasing or decreasing):
            raise ValueError(f"Slice selection requires monotonic '{dim}' coordinates")

        inside = numpy.ones(values.shape, dtype=bool)
        if selector.start is not None:
            start = _coerce_label(selector.start, values)
            inside &= (values >= start) if increasing else (values <= start)

        if selector.stop is not None:
            stop = _coerce_label(selector.stop, values)
            inside &= (values <= stop) if increasing else (values >= stop)

        idx = numpy.nonzero(inside)[0]
        if not idx.size:
            raise KeyError(f"Empty selection for '{dim}' slice {selector}")

        return slice(int(idx[0]), int(idx[-1]) + 1)

    if isinstance(selector, (list, tuple, numpy.ndarray)):
        return numpy.array(
            [_sel_label(values, label, method, dim) for label in selector], dtype="int"
        )

    return _sel_label(values, selector, method, dim)


@attr.s
class ArrayMixin(SpatialMixin):
    """Shared attributes/methods for Async/Sync Array Readers."""

    input: zarr.AsyncArray | zarr.Array = attr.ib()

    crs: CRS = attr.ib(default=None)
    transform: Affine = attr.ib(default=None)

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    # Array dimension
    # Example: ["time", "x", "y"]
    dimensions: list[str] = attr.ib(default=None)

    # Dimension
    # https://github.com/zarr-conventions/spatial#spatialdimensions
    # The list in spatial:dimensions itself is ordered by axis role: the first entry
    # names the dimension carrying the logical Y axis; the second entry
    # names the dimension carrying the logical X axis.
    # Example: ["y", "x"]
    spatial_dims: list[str] = attr.ib(default=None)

    # Coordinates
    # https://github.com/christophenoel/zarr-coords
    # Example: {"bands": {"type": "inline", "values": ["b01", "b02"]}}
    coordinates: dict[str, Any] | None = attr.ib(default=None)

    # Array shape
    height: int = attr.ib(init=False)
    width: int = attr.ib(init=False)

    # Array bounds (calculated from shape + transform)
    bounds: BBox = attr.ib(init=False)

    # Coordinate values and labels getter (cache for `_get_coordinates`)
    _coordinates: CoordinatesValues | None = attr.ib(
        init=False, default=None, eq=False, repr=False
    )

    def __attrs_post_init__(self) -> None:  # noqa: C901
        """Post init: derive height, width, count from array shape."""
        if self.input.ndim < 2:
            raise ValueError(
                f"Expected >=2D array, got {self.input.ndim}D with shape {self.input.shape}"
            )

        self.dimensions = self.dimensions or list(
            getattr(self.input.metadata, "dimension_names", [])
        )
        assert self.dimensions, (
            "Array dimensions are required, either as an argument or from zarr metadata."
        )
        assert len(self.dimensions) == self.input.ndim, (
            f"Dimensions metadata {len(self.dimensions)} does not match input array dimensions {self.input.ndim}"
        )

        # NOTE: zarr-python says attrs is of type dict[str, JSON]
        attributes = cast(dict[str, Any], self.input.attrs)
        conventions: list[dict] = attributes.get("zarr_conventions", [])

        # Spatial
        # NOTE: The transform is independent of the array's physical axis order:
        # a reader locates the X and Y array positions via dimension_names and
        # supplies the corresponding indices.
        # ref: https://github.com/zarr-conventions/spatial#spatialtransform
        _has_spatial = find_convention(conventions, SPATIAL_CONVENTION_UUID)
        if _has_spatial:
            self.spatial_dims = self.spatial_dims or attributes["spatial:dimensions"]
            self.transform = self.transform or _get_transform(attributes)

        assert self.transform, (
            "Affine transform is required, either as an argument or from `spatial` zarr_conventions."
        )
        assert self.spatial_dims, (
            "Spatial dimensions are required, either as an argument or from `spatial` zarr_conventions."
        )
        assert set(self.spatial_dims).intersection(set(self.dimensions)), (
            f"Incompatible spatial dimension {self.spatial_dims} and array dimensions {self.dimensions}"
        )

        # Proj
        _has_proj = find_convention(conventions, PROJ_CONVENTION_UUID)
        if _has_proj:
            self.crs = self.crs or _get_proj_crs(attributes)

        assert self.crs, (
            "CRS is required, either as an argument or from `proj` zarr_conventions."
        )

        y_index = self.dimensions.index(self.spatial_dims[0])
        x_index = self.dimensions.index(self.spatial_dims[1])
        shape = self.input.shape
        self.height = shape[y_index]
        self.width = shape[x_index]

        # [xmin, ymin, xmax, ymax]
        self.bounds = _ordered_bounds(self.height, self.width, self.transform)

        # Coordinates
        _has_coords = find_convention(conventions, COORDS_CONVENTION_UUID)
        if _has_coords:
            self.coordinates = self.coordinates or attributes["coords:coordinates"]

        # NOTE: coordinates are optional for non-spatial dimensions, if missing
        # we use the positions as coordinates values.
        if self.coordinates:
            assert set(self.coordinates.keys()).intersection(set(self.dimensions)), (
                f"Incompatible coordinates {list(self.coordinates.keys())} and array dimensions {self.dimensions}"
            )

    def _coordinate_arrays(self) -> dict[str, str]:
        """Return the store paths of `array` coordinates for each non-spatial dimension.

        Paths are resolved relative to the array (e.g `../time` from `sub/sst` -> `sub/time`).
        Paths starting with `/` are resolved relative to the store root (the group readers
        use them for coordinates declared at group level).
        """
        paths: dict[str, str] = {}
        for dim, coords in (self.coordinates or {}).items():
            # NOTE: only fetch coordinates used for selection (non-spatial dimensions).
            # Auxiliary coordinates (`indexed_by`) are not supported (e.g `lat(y, x)`).
            if (
                coords.get("type") != "array"
                or dim not in self.non_spatial_dims
                or "indexed_by" in coords
            ):
                continue

            path = coords["path"]
            path = posixpath.normpath(
                path.lstrip("/")
                if path.startswith("/")
                else posixpath.join(self.input.path, path)
            )
            if path == "." or path.split("/")[0] == "..":
                warnings.warn(
                    f"Invalid '{dim}' coordinates path '{coords['path']}' for array {self.input.name}.",
                    UserWarning,
                )
                continue

            paths[dim] = path

        return paths

    @cached_property
    def _minzoom(self) -> int:
        """Return dataset minzoom.

        NOTE: because a zarr.Array doesn't have overviews, minzoom is the same as maxzoom.
        """
        return self._maxzoom

    @property
    def minzoom(self):
        """Return dataset minzoom."""
        warnings.warn(
            "Accessing minzoom directly is deprecated, use get_minzoom() instead.",
            DeprecationWarning,
        )
        return self._minzoom

    @property
    def maxzoom(self):
        """Return dataset maxzoom."""
        warnings.warn(
            "Accessing maxzoom directly is deprecated, use get_maxzoom() instead.",
            DeprecationWarning,
        )
        return self._maxzoom

    @cached_property
    def non_spatial_dims(self) -> list[str]:
        """Return the non-spatial dimensions (in array order)."""
        return [dim for dim in self.dimensions if dim not in self.spatial_dims]

    def _build_coordinates(self, arrays: dict[str, numpy.ndarray]) -> CoordinatesValues:
        """Return coordinate values and labels getter for each non-spatial dimension.

        - values: derived from the `coordinates` (inline, interval or array), used for selection.
          Default to the array positions (`0, 1, ..., n - 1`) when not available.
        - labels getter: return the labels for an array of positions. Labels are the inline
          values as defined in the coordinates, formatted interval/array values or
          `{dim}{position + 1}` (e.g `time1`) when coordinates are not available.

        Args:
            arrays (dict): values fetched from the `array` coordinates (see `_coordinate_arrays`).

        NOTE: labels are created only for the requested positions (dimensions can be large).
        """
        coordinates = dict(self.coordinates or {})
        for dim, array_values in arrays.items():
            if array_values.ndim != 1:
                warnings.warn(
                    f"'{dim}' coordinates array should be 1D, got {array_values.ndim}D.",
                    UserWarning,
                )
                continue

            # NOTE: `array` coordinates are handled as `inline` coordinates
            # (temporal values are converted to ISO 8601 strings, parsed back by `_get_coordinate_values`)
            coordinates[dim] = {
                "type": "inline",
                "values": _format_coordinate_values(array_values),
            }

        out: CoordinatesValues = {}
        for dim in self.non_spatial_dims:
            size = self.input.shape[self.dimensions.index(dim)]

            values: numpy.ndarray | None = None
            if dim in coordinates:
                values = _get_coordinate_values(coordinates[dim])
                if values is not None and len(values) != size:
                    warnings.warn(
                        f"Number of '{dim}' coordinates ({len(values)}) does not match the dimension size ({size}), using positions.",
                        UserWarning,
                    )
                    values = None

            # no coordinates metadata
            if values is None:
                out[dim] = (
                    numpy.arange(size),
                    lambda pos, dim=dim: [f"{dim}{ix + 1}" for ix in pos.tolist()],  # type: ignore[misc]
                )

            # inline coordinates
            elif coordinates[dim]["type"] == "inline":
                inline_values = coordinates[dim]["values"]
                out[dim] = (
                    values,
                    lambda pos, inline_values=inline_values: [  # type: ignore[misc]
                        inline_values[ix] for ix in pos.tolist()
                    ],
                )

            else:
                out[dim] = (
                    values,
                    lambda pos, values=values: _format_coordinate_values(values[pos]),  # type: ignore[misc]
                )

        return out

    def _get_labels(
        self,
        coords_values: CoordinatesValues,
        dim: str,
        idx: int | numpy.ndarray | slice | None = None,
    ) -> list[Any]:
        """Return labels for a positional selection on a non-spatial dimension (all labels when `idx` is None)."""
        values, get_labels = coords_values[dim]
        positions = numpy.arange(len(values))
        if idx is not None:
            positions = numpy.atleast_1d(positions[idx])

        return get_labels(positions)

    def _get_non_spatial_selection(
        self,
        coords_values: CoordinatesValues,
        sel: Sequence[Selector] | None = None,
    ) -> dict[str, int | numpy.ndarray | slice]:
        """Convert label based selection to positional selection for non-spatial dimensions.

        Args:
            coords_values (dict): coordinate values and labels getter (see `_build_coordinates`).
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`).

        Returns:
            dict: positional selection per (non-spatial) dimension.

        """
        selectors: dict[str, Selector] = {}
        for selector in sel or []:
            dim = selector["dimension"]
            if dim not in self.non_spatial_dims:
                raise ValueError(
                    f"Invalid selection dimension '{dim}', should be one of {self.non_spatial_dims}"
                )

            if dim in selectors:
                raise ValueError(f"Duplicate selection for dimension '{dim}'")

            selectors[dim] = selector

        selection: dict[str, int | numpy.ndarray | slice] = {}
        for dim, (values, _) in coords_values.items():
            idx: int | numpy.ndarray | slice = (
                _sel_indexer(
                    values,
                    selectors[dim]["values"],
                    selectors[dim].get("method"),
                    dim,
                )
                if dim in selectors
                else slice(None)
            )
            selection[dim] = idx

        return selection

    def _get_read_selection(
        self,
        coords_values: CoordinatesValues,
        *,
        y_slice: slice,
        x_slice: slice,
        sel: Sequence[Selector] | None = None,
    ) -> tuple[int | numpy.ndarray | slice, ...]:
        """Build the orthogonal selection for a read and check the output size."""
        selection = self._get_non_spatial_selection(coords_values, sel)
        selection[self.spatial_dims[0]] = y_slice
        selection[self.spatial_dims[1]] = x_slice
        indexer = tuple(selection[dim] for dim in self.dimensions)

        # Output shape of the orthogonal selection (dimensions selected with a scalar are dropped)
        shape = tuple(
            len(range(*idx.indices(size))) if isinstance(idx, slice) else len(idx)
            for idx, size in zip(indexer, self.input.shape)
            if not isinstance(idx, int)
        )

        nbytes = int(numpy.prod(shape)) * self.input.dtype.itemsize
        if nbytes > MAX_ARRAY_SIZE:
            raise MaxArraySizeError(
                f"Maximum array limit {MAX_ARRAY_SIZE} reached, trying to put Array of {shape} in memory."
            )

        return indexer

    def _info(self, coords_values: CoordinatesValues | None = None) -> Info:
        """Return Dataset's info.

        Args:
            coords_values (dict, optional): add coordinate labels to the info.

        Returns:
            rio_tiler.models.Info: Dataset info.

        """
        nodata = getattr(self.input.metadata, "fill_value", None)
        if nodata is not None:
            nodata_type = "Nodata"
        else:
            nodata_type = "None"

        attrs: dict[str, Any] = cast(dict[str, Any], self.input.attrs or {})

        meta: dict[str, Any] = {
            "bounds": self.bounds,
            "crs": CRS_to_uri(self.crs) or self.crs.to_wkt(),
            "band_metadata": [],
            "band_descriptions": [],
            "dtype": self.input.dtype.name,
            "nodata_type": nodata_type,
            "colorinterp": None,
            # additional info (not in default model)
            "driver": "Zarr",
            "dimensions": self.dimensions,
            "dimensions_count": dict(zip(self.dimensions, self.input.shape)),
            "attrs": {
                k: (v.tolist() if isinstance(v, (numpy.ndarray, numpy.generic)) else v)
                for k, v in attrs.items()
            },
        }

        if coords_values is not None:
            meta["coordinates"] = {
                dim: self._get_labels(coords_values, dim) for dim in coords_values
            }

        minv, maxv = attrs.get("valid_min"), attrs.get("valid_max")
        if minv is not None and maxv is not None:
            meta["minmax"] = [(minv, maxv)]

        if nodata is not None:
            meta.update({"nodata_value": nodata.item()})

        return Info.model_validate(meta)


###############################################################################
#           AsyncArrayReader class for reading zarr AsyncArray                #
###############################################################################
@attr.s
class AsyncArrayReader(AsyncBaseReader, ArrayMixin):
    """Rio-tiler Zarr.AsyncArray Reader.

    A pure zarr-python async reader that accepts a zarr AsyncArray
    plus geospatial metadata (transform, crs) as input.

    Attributes:
        input: zarr AsyncArray (2D or 3D with bands-first layout).
        crs: Coordinate reference system.
        transform: Affine transform.
        tms: TileMatrixSet for tile operations.

    Note:
        For 3D arrays, expects bands-first layout (bands, height, width).
        For 2D arrays, treats as single-band (height, width).

    """

    input: zarr.AsyncArray = attr.ib()

    crs: CRS = attr.ib(default=None)
    transform: Affine = attr.ib(default=None)

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    # Array dimension
    # Example: ["time", "x", "y"]
    dimensions: list[str] = attr.ib(default=None)

    # Dimension
    # https://github.com/zarr-conventions/spatial#spatialdimensions
    # The list in spatial:dimensions itself is ordered by axis role: the first entry
    # names the dimension carrying the logical Y axis; the second entry
    # names the dimension carrying the logical X axis.
    # Example: ["y", "x"]
    spatial_dims: list[str] = attr.ib(default=None)

    # Coordinates
    # https://github.com/christophenoel/zarr-coords
    # Example: {"bands": {"type": "inline", "values": ["b01", "b02"]}}
    coordinates: dict[str, Any] | None = attr.ib(default=None)

    # Array shape
    height: int = attr.ib(init=False)
    width: int = attr.ib(init=False)

    # Array bounds (calculated from shape + transform)
    bounds: BBox = attr.ib(init=False)

    async def _get_coordinates(self) -> CoordinatesValues:
        """Return (cached) coordinate values and labels getter for each non-spatial dimension."""
        if self._coordinates is None:
            paths = self._coordinate_arrays()
            store = self.input.store_path.store
            arrays = await asyncio.gather(
                *(zarr.AsyncArray.open(StorePath(store, path)) for path in paths.values())
            )
            values = await asyncio.gather(
                *(array.getitem(slice(None)) for array in arrays)
            )
            self._coordinates = self._build_coordinates(
                {
                    dim: numpy.asarray(dim_values)
                    for dim, dim_values in zip(paths, values, strict=True)
                }
            )

        return self._coordinates

    async def info(self, with_coordinates: bool = False) -> Info:
        """Return Dataset's info.

        Returns:
            rio_tiler.models.Info: Dataset info.

        """
        coords = await self._get_coordinates() if with_coordinates else None
        return self._info(coords_values=coords)

    async def statistics(
        self,
        categorical: bool = False,
        categories: list[float] | None = None,
        percentiles: list[int] | None = None,
        hist_options: dict | None = None,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> dict[str, BandStatistics]:
        """Return bands statistics from a dataset.

        Args:
            categorical (bool): treat input data as categorical data. Defaults to False.
            categories (list of numbers, optional): list of categories to return value for.
            percentiles (list of numbers, optional): list of percentile values to calculate. Defaults to `[2, 98]`.
            hist_options (dict, optional): Options to forward to numpy.histogram function.
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio. Defaults to 1024.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            kwargs (optional): Options to forward to `self.preview`.

        Returns:
            dict[str, rio_tiler.models.BandStatistics]: bands statistics.

        """
        img = await self._read(sel=sel, nodata=nodata)
        if expression:
            img = img.apply_expression(expression)

        return img.statistics(
            categorical=categorical,
            categories=categories,
            percentiles=percentiles,
            hist_options=hist_options,
        )

    async def tile(
        self,
        tile_x: int,
        tile_y: int,
        tile_z: int,
        tilesize: int | None = None,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Map tile from the Dataset.

        Args:
            tile_x (int): Tile's horizontal index.
            tile_y (int): Tile's vertical index.
            tile_z (int): Tile's zoom level index.
            tilesize (int, optional): Output tile size. Defaults to TMS tilesize.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and tile spatial info.

        """
        if not self.tile_exists(tile_x, tile_y, tile_z):
            raise TileOutsideBounds(
                f"Tile(x={tile_x}, y={tile_y}, z={tile_z}) is outside bounds"
            )

        matrix = self.tms.matrix(tile_z)
        bbox = cast(
            BBox,
            self.tms.xy_bounds(Tile(x=tile_x, y=tile_y, z=tile_z)),
        )

        return await self.part(
            bbox,
            dst_crs=self.tms.rasterio_crs,
            bounds_crs=self.tms.rasterio_crs,
            sel=sel,
            expression=expression,
            max_size=None,
            height=tilesize or matrix.tileHeight,
            width=tilesize or matrix.tileWidth,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

    async def part(  # noqa: C901
        self,
        bbox: BBox,
        dst_crs: CRS | None = None,
        bounds_crs: CRS = WGS84_CRS,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Part of a Dataset.

        Args:
            bbox (tuple): Output bounds (left, bottom, right, top) in target crs.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to bounds_crs.
            bounds_crs (rasterio.crs.CRS, optional): CRS of the input bounds. Defaults to WGS84.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        bounds_crs = CRS.from_user_input(bounds_crs)
        dst_crs = CRS.from_user_input(dst_crs) if dst_crs else bounds_crs

        # 1. Transform output bbox from bounds_crs → output_crs
        if bounds_crs != dst_crs:
            bbox = transform_bounds(bounds_crs, dst_crs, *bbox, densify_pts=21)

        # 2. Estimate output shape and read window
        height, width, dst_bounds = estimate_output(
            dataset_crs=self.crs,
            dataset_transform=self.transform,  # type: ignore
            output_bounds=bbox,
            output_crs=dst_crs,
            output_height=height,
            output_width=width,
            max_size=max_size,
        )

        # 3. Build pixel window from bounds in dataset CRS
        window = window_from_bounds(*dst_bounds, transform=self.transform)

        # 4. Get Y/X slices (clamped to array bounds)
        # NOTE: resampling kernels other than `nearest` need neighbouring pixels
        pad = 0 if reproject_method == resampling_method == "nearest" else 1
        y_slice, x_slice = _get_slices(window, self.height, self.width, pad=pad)

        # 5. Read data from zarr array
        img = await self._read(
            y_slice=y_slice,
            x_slice=x_slice,
            sel=sel,
            nodata=nodata,
        )

        # 6. Reproject/resample to output CRS and dimensions
        img = await run_sync(
            warp,
            img,
            dst_crs=dst_crs,
            dst_bounds=bbox,
            dst_width=width,
            dst_height=height,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
        )

        if expression:
            img = img.apply_expression(expression)

        return img

    async def preview(
        self,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        dst_crs: CRS | None = None,
        max_size: int | None = 1024,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        resampling_method: RIOResampling = "nearest",
        reproject_method: WarpResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a preview of a Dataset.

        Args:
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to None (same as input).
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio. Defaults to 1024.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            resampling_method (str, optional): GDAL Resampling method to use when resizing. Defaults to "nearest".
            reproject_method (str, optional): GDAL Resampling method to use when reprojecting. Defaults to "nearest".

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        dst_crs = CRS.from_user_input(dst_crs) if dst_crs else self.crs

        # 1. Determine output shape
        # get height/width of the dataset in the output CRS
        dst_width: int = self.width
        dst_height: int = self.height
        if dst_crs != self.crs:
            # Get shape of the dataset in the output CRS
            _, dst_width, dst_height = calculate_default_transform(  # type: ignore
                self.crs, dst_crs, self.width, self.height, *self.bounds
            )

        height, width = output_size(
            dataset_height=dst_height,
            dataset_width=dst_width,
            output_height=height,
            output_width=width,
            max_size=max_size,
        )

        # 2. Read data
        img = await self._read(sel=sel, nodata=nodata)
        if expression:
            img = img.apply_expression(expression)

        # 3. Reproject if needed
        if dst_crs != self.crs:
            img = await run_sync(
                img.reproject,
                dst_crs=dst_crs,
                reproject_method=reproject_method,
            )

        # 4. Resize
        if width != img.width or height != img.height:
            img = await run_sync(
                img.resize,
                width=width,
                height=height,
                resampling_method=resampling_method,
            )

        return img

    async def point(
        self,
        lon: float,
        lat: float,
        coord_crs: CRS = WGS84_CRS,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> PointData:
        """Read a value from a Dataset.

        Args:
            lon (float): Longitude.
            lat (float): Latitude.
            coord_crs (rasterio.crs.CRS, optional): Coordinate Reference System of the input coords. Defaults to `epsg:4326`.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression: (str, optional): Expression to apply on the pixel values. Defaults to `None`.
            nodata: (int or float, optional): Overwrite dataset internal nodata value. Defaults to `None`.

        Returns:
            PointData: Pixel value per bands/assets.

        """
        coordinates = (lon, lat)
        if coord_crs != self.crs:
            xs, ys = transform_coords(coord_crs, self.crs, [lon], [lat])
            lon, lat = xs[0], ys[0]

        dataset_min_lon, dataset_min_lat, dataset_max_lon, dataset_max_lat = self.bounds
        # check if latitude is inverted
        if dataset_min_lat > dataset_max_lat:
            warnings.warn(
                "BoundingBox of the dataset is inverted (minLat > maxLat).",
                UserWarning,
            )

        dataset_min_lat, dataset_max_lat = (
            min(dataset_min_lat, dataset_max_lat),
            max(dataset_min_lat, dataset_max_lat),
        )
        if not (
            (dataset_min_lon < lon < dataset_max_lon)
            and (dataset_min_lat < lat < dataset_max_lat)
        ):
            raise PointOutsideBounds("Point is outside dataset bounds")

        y, x = rowcol(self.transform, lon, lat)
        # NOTE: with a rotated transform, a point within the bounds can still be outside the array
        if not (0 <= y < self.height and 0 <= x < self.width):
            raise PointOutsideBounds("Point is outside dataset bounds")

        img = await self._read(
            y_slice=slice(y, y + 1),
            x_slice=slice(x, x + 1),
            sel=sel,
            nodata=nodata,
        )

        pt = PointData(
            img.array[..., 0, 0],
            band_names=img.band_names,
            band_descriptions=img.band_descriptions,
            dimensions=img.dimensions[:-2],
            coordinates=coordinates,
            crs=coord_crs,
            pixel_location=(cast(int, x), cast(int, y)),
            nodata=img.nodata,
            metadata=img.metadata,
        )
        if expression:
            pt = pt.apply_expression(expression)

        return pt

    async def feature(
        self,
        shape: dict,
        dst_crs: CRS | None = None,
        shape_crs: CRS = WGS84_CRS,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Dataset for a GeoJSON feature.

        Args:
            shape (dict): Valid GeoJSON feature.
            dst_crs (rasterio.crs.CRS, optional): Overwrite target coordinate reference system.
            shape_crs (rasterio.crs.CRS, optional): Input geojson coordinate reference system. Defaults to `epsg:4326`.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        shape = _validate_shape_input(shape)

        if not dst_crs:
            dst_crs = shape_crs

        # Get BBOX of the polygon
        bbox = featureBounds(shape)

        img = await self.part(
            bbox,
            dst_crs=dst_crs,
            bounds_crs=shape_crs,
            sel=sel,
            expression=expression,
            max_size=max_size,
            height=height,
            width=width,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

        if dst_crs != shape_crs:
            shape = transform_geom(shape_crs, dst_crs, shape)

        cutline_mask = (
            await run_sync(
                rasterize,
                [shape],
                out_shape=(img.height, img.width),
                transform=img.transform,
                all_touched=True,  # Mandatory for matching masks at different resolutions
                default_value=0,
                fill=1,
                dtype="uint8",
            )
        ).astype("bool")

        img.cutline_mask = cutline_mask
        img.array.mask = numpy.where(~cutline_mask, img.array.mask, True)

        return img

    async def _read(
        self,
        *,
        y_slice: slice | None = None,
        x_slice: slice | None = None,
        sel: Sequence[Selector] | None = None,
        nodata: NoData | None = None,
    ) -> ImageData:
        """Read data from zarr AsyncArray.

        Args:
            y_slice: index along the Y-axis dimension (named in self.spatial_dim[0]).
            x_slice: index along the X-axis dimension (named in self.spatial_dim[1])
            sel (list of Selector, optional): label based selection for non-spatial dimensions.
            nodata (int or float, optional): Overwrite dataset internal nodata value.

        Returns:
            ImageData: Image data with shape (*non-spatial dimensions, height, width), mask and spatial info.

        """
        y_slice = y_slice or slice(None)
        x_slice = x_slice or slice(None)

        coords_values = await self._get_coordinates()
        selection = self._get_read_selection(
            coords_values, y_slice=y_slice, x_slice=x_slice, sel=sel
        )
        data = numpy.asarray(await self.input.get_orthogonal_selection(selection))

        # Dimensions selected with a scalar (e.g `{"dimension": "time", "values": "2025-01-01"}`)
        # are dropped by the orthogonal selection
        dims = [
            d for d, idx in zip(self.dimensions, selection) if not isinstance(idx, int)
        ]

        # Make sure data is in form of (*non-spatial dimensions, height, width)
        data = numpy.moveaxis(
            data,
            [dims.index(self.spatial_dims[0]), dims.index(self.spatial_dims[1])],
            [-2, -1],
        )

        # Re-order dims to match the data order (*non-spatial dimensions, y, x)
        dims = [d for d in dims if d not in self.spatial_dims] + self.spatial_dims

        # Ensure at least 3D shape
        if data.ndim == 2:
            data = numpy.expand_dims(data, axis=0)

        masked_data = numpy.ma.MaskedArray(data)

        # if data has Nodata then we simply make sure the mask == the nodata
        nodata = (
            nodata
            if nodata is not None
            else getattr(self.input.metadata, "fill_value", None)
        )
        if nodata is not None:
            if numpy.isnan(nodata):
                masked_data.mask = numpy.isnan(masked_data.data)
            else:
                masked_data.mask = masked_data.data == nodata

        # Calculate bounds for the read window
        read_height, read_width = data.shape[-2:]
        y_start, _, _ = y_slice.indices(self.height)
        x_start, _, _ = x_slice.indices(self.width)
        read_transform = self.transform @ Affine.translation(x_start, y_start)
        if read_transform.b == read_transform.d == 0 and read_transform.e > 0:
            # Rows stored south to north: return them north-up, as XarrayReader does
            masked_data = cast(numpy.ma.MaskedArray, numpy.flip(masked_data, axis=-2))
            read_transform = read_transform @ Affine(1, 0, 0, 0, -1, read_height)
        read_bounds = array_bounds(read_height, read_width, read_transform)

        img_meta = {
            "selected": {
                d: self._get_labels(coords_values, d, idx)
                for d, idx in zip(self.dimensions, selection)
                if d in self.non_spatial_dims
            },
        }

        # labels for band_descriptions
        band_descriptions = {
            d: list(map(str, self._get_labels(coords_values, d, idx)))
            for d, idx in zip(self.dimensions, selection)
            # when idx is a scalar, the dimension is dropped from the selection
            # thus we don't need to have the band_descriptions for the dim
            if d in self.non_spatial_dims and not isinstance(idx, int)
        }

        # Case 1 (3D arrays): For 3D arrays we set band_descriptions to list[str]
        if band_descriptions and len(dims) < 4:
            non_spatial_dims = [d for d in dims if d not in self.spatial_dims]
            band_descriptions = band_descriptions[non_spatial_dims[0]]  # type: ignore [assignment]

        # Case 2 (2D arrays): If band_descriptions is not provided, generate default names for bands
        # with dimension `b`
        elif not band_descriptions:
            band_descriptions = [f"b{i + 1}" for i in range(data.shape[0])]  # type: ignore [assignment]
            dims = ["b"] + self.spatial_dims

        return ImageData(  # type: ignore
            masked_data,
            bounds=read_bounds,
            crs=self.crs,
            transform=read_transform,
            band_descriptions=band_descriptions,
            dimensions=dims,
            nodata=nodata,
            metadata=img_meta if sel else {},
        )


###############################################################################
#                 ArrayReader class for reading zarr Array                    #
###############################################################################
@attr.s
class ArrayReader(BaseReader, ArrayMixin):
    """Rio-tiler Zarr.Array Reader.

    A pure zarr-python sync reader that accepts a zarr.Array
    plus geospatial metadata (transform, crs) as input.

    Attributes:
        input: zarr Array (2D or 3D with bands-first layout).
        crs: Coordinate reference system.
        transform: Affine transform.
        tms: TileMatrixSet for tile operations.

    Note:
        For 3D arrays, expects bands-first layout (bands, height, width).
        For 2D arrays, treats as single-band (height, width).

    """

    input: zarr.Array = attr.ib()

    crs: CRS = attr.ib(default=None)
    transform: Affine = attr.ib(default=None)

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    # Array dimension
    # Example: ["time", "x", "y"]
    dimensions: list[str] = attr.ib(default=None)

    # Dimension
    # https://github.com/zarr-conventions/spatial#spatialdimensions
    # The list in spatial:dimensions itself is ordered by axis role: the first entry
    # names the dimension carrying the logical Y axis; the second entry
    # names the dimension carrying the logical X axis.
    # Example: ["y", "x"]
    spatial_dims: list[str] = attr.ib(default=None)

    # Coordinates
    # https://github.com/christophenoel/zarr-coords
    # Example: {"bands": {"type": "inline", "values": ["b01", "b02"]}}
    coordinates: dict[str, Any] | None = attr.ib(default=None)

    # Array shape
    height: int = attr.ib(init=False)
    width: int = attr.ib(init=False)

    # Array bounds (calculated from shape + transform)
    bounds: BBox = attr.ib(init=False)

    def _get_coordinates(self) -> CoordinatesValues:
        """Return (cached) coordinate values and labels getter for each non-spatial dimension."""
        if self._coordinates is None:
            store = self.input.store_path.store
            self._coordinates = self._build_coordinates(
                {
                    dim: numpy.asarray(zarr.open_array(store, path=path, mode="r")[...])
                    for dim, path in self._coordinate_arrays().items()
                }
            )

        return self._coordinates

    def info(self, with_coordinates: bool = False) -> Info:
        """Return Dataset's info.

        Returns:
            rio_tiler.models.Info: Dataset info.

        """
        coords = self._get_coordinates() if with_coordinates else None
        return self._info(coords_values=coords)

    def statistics(
        self,
        categorical: bool = False,
        categories: list[float] | None = None,
        percentiles: list[int] | None = None,
        hist_options: dict | None = None,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> dict[str, BandStatistics]:
        """Return bands statistics from a dataset.

        Args:
            categorical (bool): treat input data as categorical data. Defaults to False.
            categories (list of numbers, optional): list of categories to return value for.
            percentiles (list of numbers, optional): list of percentile values to calculate. Defaults to `[2, 98]`.
            hist_options (dict, optional): Options to forward to numpy.histogram function.
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio. Defaults to 1024.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            kwargs (optional): Options to forward to `self.preview`.

        Returns:
            dict[str, rio_tiler.models.BandStatistics]: bands statistics.

        """
        img = self._read(sel=sel, nodata=nodata)
        if expression:
            img = img.apply_expression(expression)

        return img.statistics(
            categorical=categorical,
            categories=categories,
            percentiles=percentiles,
            hist_options=hist_options,
        )

    def tile(
        self,
        tile_x: int,
        tile_y: int,
        tile_z: int,
        tilesize: int | None = None,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Map tile from the Dataset.

        Args:
            tile_x (int): Tile's horizontal index.
            tile_y (int): Tile's vertical index.
            tile_z (int): Tile's zoom level index.
            tilesize (int, optional): Output tile size. Defaults to TMS tilesize.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.
            resampling_method (str, optional): Resampling method for array read. Defaults to "nearest".

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and tile spatial info.

        """
        if not self.tile_exists(tile_x, tile_y, tile_z):
            raise TileOutsideBounds(
                f"Tile(x={tile_x}, y={tile_y}, z={tile_z}) is outside bounds"
            )

        matrix = self.tms.matrix(tile_z)
        bbox = cast(
            BBox,
            self.tms.xy_bounds(Tile(x=tile_x, y=tile_y, z=tile_z)),
        )

        return self.part(
            bbox,
            dst_crs=self.tms.rasterio_crs,
            bounds_crs=self.tms.rasterio_crs,
            sel=sel,
            expression=expression,
            max_size=None,
            height=tilesize or matrix.tileHeight,
            width=tilesize or matrix.tileWidth,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

    def part(  # noqa: C901
        self,
        bbox: BBox,
        dst_crs: CRS | None = None,
        bounds_crs: CRS = WGS84_CRS,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Part of a Dataset.

        Args:
            bbox (tuple): Output bounds (left, bottom, right, top) in target crs.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to bounds_crs.
            bounds_crs (rasterio.crs.CRS, optional): CRS of the input bounds. Defaults to WGS84.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (str, optional): Resampling method for array read. Defaults to "nearest".

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        bounds_crs = CRS.from_user_input(bounds_crs)
        dst_crs = CRS.from_user_input(dst_crs) if dst_crs else bounds_crs

        # 1. Transform output bbox from bounds_crs → output_crs
        if bounds_crs != dst_crs:
            bbox = transform_bounds(bounds_crs, dst_crs, *bbox, densify_pts=21)

        # 2. Estimate output shape and read window
        height, width, dst_bounds = estimate_output(
            dataset_crs=self.crs,
            dataset_transform=self.transform,  # type: ignore
            output_bounds=bbox,
            output_crs=dst_crs,
            output_height=height,
            output_width=width,
            max_size=max_size,
        )

        # 3. Build pixel window from bounds in dataset CRS
        window = window_from_bounds(*dst_bounds, transform=self.transform)

        # 4. Get Y/X slices (clamped to array bounds)
        # NOTE: resampling kernels other than `nearest` need neighbouring pixels
        pad = 0 if reproject_method == resampling_method == "nearest" else 1
        y_slice, x_slice = _get_slices(window, self.height, self.width, pad=pad)

        # 5. Read data from zarr array
        img = self._read(
            sel=sel,
            y_slice=y_slice,
            x_slice=x_slice,
            nodata=nodata,
        )

        # 6. Reproject/resample to output CRS and dimensions
        img = warp(
            img,
            dst_crs=dst_crs,
            dst_bounds=bbox,
            dst_width=width,
            dst_height=height,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
        )

        if expression:
            img = img.apply_expression(expression)

        return img

    def preview(
        self,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        dst_crs: CRS | None = None,
        max_size: int | None = 1024,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        resampling_method: RIOResampling = "nearest",
        reproject_method: WarpResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a preview of a Dataset.

        Args:
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to None (same as input).
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio. Defaults to 1024.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            resampling_method (str, optional): GDAL Resampling method to use when resizing. Defaults to "nearest".
            reproject_method (str, optional): GDAL Resampling method to use when reprojecting. Defaults to "nearest".

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        dst_crs = CRS.from_user_input(dst_crs) if dst_crs else self.crs

        # 1. Determine output shape
        # get height/width of the dataset in the output CRS
        dst_width: int = self.width
        dst_height: int = self.height
        if dst_crs != self.crs:
            # Get shape of the dataset in the output CRS
            _, dst_width, dst_height = calculate_default_transform(  # type: ignore
                self.crs, dst_crs, self.width, self.height, *self.bounds
            )

        height, width = output_size(
            dataset_height=dst_height,
            dataset_width=dst_width,
            output_height=height,
            output_width=width,
            max_size=max_size,
        )

        # 2. Read data
        img = self._read(sel=sel, nodata=nodata)
        if expression:
            img = img.apply_expression(expression)

        # 3. Reproject if needed
        if dst_crs != self.crs:
            img = img.reproject(
                dst_crs=dst_crs,
                reproject_method=reproject_method,
            )

        # 4. Resize
        if width != img.width or height != img.height:
            img = img.resize(
                width=width,
                height=height,
                resampling_method=resampling_method,
            )

        return img

    def point(
        self,
        lon: float,
        lat: float,
        coord_crs: CRS = WGS84_CRS,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> PointData:
        """Read a value from a Dataset.

        Args:
            lon (float): Longitude.
            lat (float): Latitude.
            coord_crs (rasterio.crs.CRS, optional): Coordinate Reference System of the input coords. Defaults to `epsg:4326`.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression: (str, optional): Expression to apply on the pixel values. Defaults to `None`.
            nodata: (int or float, optional): Overwrite dataset internal nodata value. Defaults to `None`.

        Returns:
            PointData: Pixel value per bands/assets.

        """
        coordinates = (lon, lat)
        if coord_crs != self.crs:
            xs, ys = transform_coords(coord_crs, self.crs, [lon], [lat])
            lon, lat = xs[0], ys[0]

        dataset_min_lon, dataset_min_lat, dataset_max_lon, dataset_max_lat = self.bounds
        # check if latitude is inverted
        if dataset_min_lat > dataset_max_lat:
            warnings.warn(
                "BoundingBox of the dataset is inverted (minLat > maxLat).",
                UserWarning,
            )

        dataset_min_lat, dataset_max_lat = (
            min(dataset_min_lat, dataset_max_lat),
            max(dataset_min_lat, dataset_max_lat),
        )
        if not (
            (dataset_min_lon < lon < dataset_max_lon)
            and (dataset_min_lat < lat < dataset_max_lat)
        ):
            raise PointOutsideBounds("Point is outside dataset bounds")

        y, x = rowcol(self.transform, lon, lat)
        # NOTE: with a rotated transform, a point within the bounds can still be outside the array
        if not (0 <= y < self.height and 0 <= x < self.width):
            raise PointOutsideBounds("Point is outside dataset bounds")

        img = self._read(
            y_slice=slice(y, y + 1),
            x_slice=slice(x, x + 1),
            sel=sel,
            nodata=nodata,
        )

        pt = PointData(
            img.array[..., 0, 0],
            band_names=img.band_names,
            band_descriptions=img.band_descriptions,
            dimensions=img.dimensions[:-2],
            coordinates=coordinates,
            crs=coord_crs,
            pixel_location=(cast(int, x), cast(int, y)),
            nodata=img.nodata,
            metadata=img.metadata,
        )
        if expression:
            pt = pt.apply_expression(expression)

        return pt

    def feature(
        self,
        shape: dict,
        dst_crs: CRS | None = None,
        shape_crs: CRS = WGS84_CRS,
        sel: Sequence[Selector] | None = None,
        expression: str | None = None,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Dataset for a GeoJSON feature.

        Args:
            shape (dict): Valid GeoJSON feature.
            dst_crs (rasterio.crs.CRS, optional): Overwrite target coordinate reference system.
            shape_crs (rasterio.crs.CRS, optional): Input geojson coordinate reference system. Defaults to `epsg:4326`.
            sel (list of Selector, optional): label based selection for non-spatial dimensions (e.g `[{"dimension": "time", "values": "2025-01-01", "method": "nearest"}, {"dimension": "z", "values": [10, 20]}]`). Dimensions without coordinates use positions.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        shape = _validate_shape_input(shape)

        if not dst_crs:
            dst_crs = shape_crs

        # Get BBOX of the polygon
        bbox = featureBounds(shape)

        img = self.part(
            bbox,
            dst_crs=dst_crs,
            bounds_crs=shape_crs,
            sel=sel,
            expression=expression,
            max_size=max_size,
            height=height,
            width=width,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

        if dst_crs != shape_crs:
            shape = transform_geom(shape_crs, dst_crs, shape)

        cutline_mask = rasterize(
            [shape],
            out_shape=(img.height, img.width),
            transform=img.transform,
            all_touched=True,  # Mandatory for matching masks at different resolutions
            default_value=0,
            fill=1,
            dtype="uint8",
        ).astype("bool")

        img.cutline_mask = cutline_mask
        img.array.mask = numpy.where(~cutline_mask, img.array.mask, True)

        return img

    def _read(
        self,
        *,
        y_slice: slice | None = None,
        x_slice: slice | None = None,
        sel: Sequence[Selector] | None = None,
        nodata: NoData | None = None,
    ) -> ImageData:
        """Read data from zarr Array.

        Args:
            y_slice: index along the Y-axis dimension (named in self.spatial_dim[0]).
            x_slice: index along the X-axis dimension (named in self.spatial_dim[1])
            sel (list of Selector, optional): label based selection for non-spatial dimensions.
            nodata (int or float, optional): Overwrite dataset internal nodata value.

        Returns:
            ImageData: Image data with shape (*non-spatial dimensions, height, width), mask and spatial info.

        """
        y_slice = y_slice or slice(None)
        x_slice = x_slice or slice(None)

        coords_values = self._get_coordinates()
        selection = self._get_read_selection(
            coords_values, y_slice=y_slice, x_slice=x_slice, sel=sel
        )
        data = numpy.asarray(self.input.get_orthogonal_selection(selection))

        # Dimensions selected with a scalar (e.g `{"dimension": "time", "values": "2025-01-01"}`)
        # are dropped by the orthogonal selection
        dims = [
            d for d, idx in zip(self.dimensions, selection) if not isinstance(idx, int)
        ]

        # Make sure data is in form of (*non-spatial dimensions, height, width)
        data = numpy.moveaxis(
            data,
            [dims.index(self.spatial_dims[0]), dims.index(self.spatial_dims[1])],
            [-2, -1],
        )

        # Re-order dims to match the data order (*non-spatial dimensions, y, x)
        dims = [d for d in dims if d not in self.spatial_dims] + self.spatial_dims

        # Ensure at least 3D shape
        if data.ndim == 2:
            data = numpy.expand_dims(data, axis=0)

        masked_data = numpy.ma.MaskedArray(data)

        # if data has Nodata then we simply make sure the mask == the nodata
        nodata = (
            nodata
            if nodata is not None
            else getattr(self.input.metadata, "fill_value", None)
        )
        if nodata is not None:
            if numpy.isnan(nodata):
                masked_data.mask = numpy.isnan(masked_data.data)
            else:
                masked_data.mask = masked_data.data == nodata

        # Calculate bounds for the read window
        read_height, read_width = data.shape[-2:]
        y_start, _, _ = y_slice.indices(self.height)
        x_start, _, _ = x_slice.indices(self.width)
        read_transform = self.transform @ Affine.translation(x_start, y_start)
        if read_transform.b == read_transform.d == 0 and read_transform.e > 0:
            # Rows stored south to north: return them north-up, as XarrayReader does
            masked_data = cast(numpy.ma.MaskedArray, numpy.flip(masked_data, axis=-2))
            read_transform = read_transform @ Affine(1, 0, 0, 0, -1, read_height)
        read_bounds = array_bounds(read_height, read_width, read_transform)

        img_meta = {
            "selected": {
                d: self._get_labels(coords_values, d, idx)
                for d, idx in zip(self.dimensions, selection)
                if d in self.non_spatial_dims
            },
        }

        # labels for band_descriptions
        band_descriptions = {
            d: list(map(str, self._get_labels(coords_values, d, idx)))
            for d, idx in zip(self.dimensions, selection)
            # when idx is a scalar, the dimension is dropped from the selection
            # thus we don't need to have the band_descriptions for the dim
            if d in self.non_spatial_dims and not isinstance(idx, int)
        }

        # Case 1 (3D arrays): For 3D arrays we set band_descriptions to list[str]
        if band_descriptions and len(dims) < 4:
            non_spatial_dims = [d for d in dims if d not in self.spatial_dims]
            band_descriptions = band_descriptions[non_spatial_dims[0]]  # type: ignore [assignment]

        # Case 2 (2D arrays): If band_descriptions is not provided, generate default names for bands
        # with dimension `b`
        elif not band_descriptions:
            band_descriptions = [f"b{i + 1}" for i in range(data.shape[0])]  # type: ignore [assignment]
            dims = ["b"] + self.spatial_dims

        return ImageData(  # type: ignore
            masked_data,
            bounds=read_bounds,
            crs=self.crs,
            transform=read_transform,
            band_descriptions=band_descriptions,
            dimensions=dims,
            nodata=nodata,
            metadata=img_meta if sel else {},
        )


def _ordered_bounds(height: int, width: int, transform: Affine) -> BBox:
    """Array bounds as (west, south, east, north), also for a south-up transform (positive y step)."""
    west, south, east, north = array_bounds(height, width, transform)
    return min(west, east), min(south, north), max(west, east), max(south, north)


def _get_zoom(
    tms: TileMatrixSet,
    crs: CRS,
    width: int,
    height: int,
    bounds: BBox,
) -> int:
    """Get MaxZoom for a Group."""
    tms_crs = tms.rasterio_crs
    if crs != tms_crs:
        transform, _, _ = calculate_default_transform(
            crs,
            tms_crs,
            width,
            height,
            *bounds,
        )
    else:
        transform = from_bounds(*bounds, width, height)

    resolution = max(abs(transform[0]), abs(transform[4]))
    return tms.zoom_for_res(resolution)


class ArrayMetadata(TypedDict):
    """Array Metadata."""

    array: zarr.AsyncArray | zarr.Array
    crs: CRS
    transform: Affine
    height: int
    width: int
    dimensions: list[str]
    spatial_dims: list[str]
    coordinates: dict[str, Any] | None


class GroupMetadata(TypedDict):
    """Group Metadata."""

    crs: CRS | None
    bbox: BBox | None
    transform: Affine | None
    multiscale: bool
    arrays: dict[str, list[ArrayMetadata]]
    # number of (>=2D) arrays skipped because of missing/invalid metadata
    invalid_arrays: int


class VariableMetadata(TypedDict):
    """Variable Metadata."""

    name: str
    group: str | None
    long_name: str
    dimensions: list[str]
    selectable_dimensions: dict[str, Any]
    dtype: str
    valid_min: float | None
    valid_max: float | None
    multiscale: bool


def _selectable_dimensions(metadata: ArrayMetadata) -> dict[str, Any]:
    """Return the selectable (non-spatial) dimensions and their zarr-coords coordinates.

    Describes the values users can pass to `sel` (e.g to build a visual product).
    Dimensions without coordinates get a default (position based) interval.
    """
    coordinates = metadata["coordinates"] or {}
    return {
        dim: coordinates.get(dim)
        # NOTE: `end` is inclusive (see `_get_coordinate_values`)
        or {"type": "interval", "start": 0, "end": size - 1, "step": 1}
        for dim, size in zip(metadata["dimensions"], metadata["array"].shape)
        if dim not in metadata["spatial_dims"]
    }


def calculate_output_transform(
    crs: CRS,
    bounds: BBox,
    height: int,
    width: int,
    out_crs: CRS,
    *,
    out_bounds: BBox | None = None,
    out_max_size: int | None = None,
    out_height: int | None = None,
    out_width: int | None = None,
) -> Affine:
    """Calculate Reprojected Dataset transform."""
    # 1. get the `whole` reprojected dataset transfrom, shape and bounds
    dst_transform, dst_width, dst_height = calculate_default_transform(
        crs,
        out_crs,
        width,
        height,
        *bounds,
    )

    # If no bounds we assume the full dataset bounds
    out_bounds = out_bounds or array_bounds(dst_height, dst_width, dst_transform)

    # output Bounds
    w, s, e, n = out_bounds

    # adjust dataset virtual output shape/transform
    dst_width = max(1, round((e - w) / dst_transform.a))
    dst_height = max(1, round((s - n) / dst_transform.e))

    # Output Transform in Output CRS
    dst_transform = from_bounds(w, s, e, n, dst_width, dst_height)

    # 2. adjust output size based on max_size if
    # - not input width/height
    # - max_size < dst_width and dst_height
    if out_max_size:
        out_height, out_width = _get_width_height(out_max_size, dst_height, dst_width)

    elif out_height or out_width:
        if not out_height or not out_width:
            # get the size's ratio of the reprojected dataset
            ratio = dst_height / dst_width
            if out_width:
                out_height = math.ceil(out_width * ratio)
            else:
                out_width = math.ceil(out_height / ratio)

    out_height = out_height or dst_height
    out_width = out_width or dst_width

    # Get the transform in the Dataset CRS
    transform, _, _ = calculate_default_transform(
        out_crs,
        crs,
        out_width,
        out_height,
        *out_bounds,
    )

    return transform


def get_target_resolution(
    *,
    input_crs: CRS,
    output_crs: CRS,
    input_height: int,
    input_width: int,
    input_transform: Affine,
    output_bounds: BBox | None = None,
    output_max_size: int | None = None,
    output_height: int | None = None,
    output_width: int | None = None,
) -> float:
    """Get Target Resolution."""
    input_bounds = _ordered_bounds(input_height, input_width, input_transform)

    # Get Target expected resolution in Dataset CRS
    # 1. Reprojection
    if output_crs and output_crs != input_crs:
        dst_transform = calculate_output_transform(
            input_crs,
            input_bounds,
            input_height,
            input_width,
            output_crs,
            # bounds is supposed to be in output_crs
            out_bounds=output_bounds,
            out_max_size=output_max_size,
            out_height=output_height,
            out_width=output_width,
        )
        return dst_transform.a

    # 2. No Reprojection
    # If no bounds we assume the full dataset bounds
    bounds = output_bounds or input_bounds
    window = window_from_bounds(*bounds, transform=input_transform)
    if output_max_size:
        output_height, output_width = _get_width_height(
            output_max_size, round(window.height), round(window.width)
        )

    elif has_width_or_height(output_width, output_height):
        ratio = window.height / window.width
        if output_width:
            output_height = math.ceil(output_width * ratio)
        else:
            output_width = math.ceil(output_height / ratio)

    height = output_height or max(1, round(window.height))
    width = output_width or max(1, round(window.width))
    return from_bounds(*bounds, height=height, width=width).a


def get_multiscale_level(
    variable_metadata: list[ArrayMetadata],
    target_res: float,
    resampling_method: RIOResampling = "nearest",
) -> ArrayMetadata:
    """Return the multiscale level corresponding to the desired resolution.

    The level is selected with GDAL's overview rule (see `rio_tiler._warp.get_overview_level`):
    the most downsampled level whose resolution is lower than `target_res * threshold`,
    with `threshold = 1.2` for `nearest` and `1.0` for other resampling methods.

    """
    # NOTE: pixel size along the X/Y axes, valid for rotated transforms
    resolutions = [
        min(
            math.hypot(ms["transform"][0], ms["transform"][1]),
            math.hypot(ms["transform"][3], ms["transform"][4]),
        )
        for ms in variable_metadata
    ]

    # Full resolution level and the other levels (overviews) sorted from finest to coarsest
    full_idx = min(range(len(resolutions)), key=lambda i: resolutions[i])
    full_res = resolutions[full_idx]
    overviews = sorted(
        (i for i in range(len(resolutions)) if i != full_idx),
        key=lambda i: resolutions[i],
    )

    level = get_overview_level(
        [resolutions[i] / full_res for i in overviews],
        target_res / full_res,
        resampling_method,
    )
    return variable_metadata[overviews[level - 1] if level else full_idx]


@attr.s
class GroupMixin(SpatialMixin):
    """Shared attributes/methods for Async/Sync Group Readers."""

    input: zarr.AsyncGroup | zarr.Group = attr.ib()

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    crs: CRS = attr.ib(init=False)
    transform: Affine = attr.ib(init=False, default=None)

    # Group shape
    height: int = attr.ib(init=False, default=None)
    width: int = attr.ib(init=False, default=None)

    # Group bounds (calculated from shape + transform)
    bounds: BBox = attr.ib(init=False)

    _group_var_sep: str = ":"

    def __attrs_post_init__(self) -> None:
        """Post init: derive height, width, count from array shape."""
        attributes = cast(dict[str, Any], self.input.attrs)
        conventions: list[dict] = attributes.get("zarr_conventions", [])

        # Default CRS/Bounds for a Zarr Store
        self.crs = WGS84_CRS
        self.bounds = (-180.0, -90.0, 180.0, 90.0)

        transform: Affine | None = None
        height: int | None = None
        width: int | None = None
        bounds: BBox | None = None
        if find_convention(conventions, SPATIAL_CONVENTION_UUID) and find_convention(
            conventions, PROJ_CONVENTION_UUID
        ):
            # CRS
            crs = _get_proj_crs(attributes)

            if bbox := attributes.get("spatial:bbox"):
                bounds = tuple(bbox)

            # Transform
            # Case 1: Transform at group level
            transform = _get_transform(attributes)

            if spatial_shape := attributes.get("spatial:shape"):
                height, width = spatial_shape[-2:]

            # Case 2: check multiscales for transform and shape
            if find_convention(conventions, MULTISCALE_CONVENTION_UUID):
                # NOTE: the layout order is not defined by the convention,
                # find the highest resolution level using the transforms
                high_res_transform, high_res = min(
                    (
                        (tr, layout)
                        for layout in attributes["multiscales"]["layout"]
                        if (tr := _get_transform({**attributes, **layout}))
                    ),
                    key=lambda x: min(
                        math.hypot(x[0].a, x[0].b), math.hypot(x[0].d, x[0].e)
                    ),
                    default=(None, attributes["multiscales"]["layout"][0]),
                )

                if bbox := high_res.get("spatial:bbox"):
                    bounds = bounds or tuple(bbox)

                transform = transform or high_res_transform

                if spatial_shape := high_res.get("spatial:shape"):
                    h, w = spatial_shape[-2:]
                    height = height or h
                    width = width or w

            # NOTE: `spatial:transform` is authoritative, `spatial:bbox` is only
            # an approximate extent (and can cross the antimeridian).
            # ref: https://github.com/zarr-conventions/spatial#which-one-should-i-use-when-spatialbbox-and-spatialtransform-do-not-agree
            if all([width, height, transform]):
                bounds = _ordered_bounds(height, width, transform)

            if bounds:
                self.crs = crs
                self.bounds = bounds
                if transform:
                    self.transform = transform

            if all([height, width]):
                self.height = height
                self.width = width

    @cached_property
    def _minzoom(self) -> int:
        """Calculate dataset minimum zoom level."""
        attributes = cast(dict[str, Any], self.input.attrs)

        conventions: list[dict] = attributes.get("zarr_conventions", [])
        if find_convention(conventions, MULTISCALE_CONVENTION_UUID):
            # NOTE: the layout order is not defined by the convention,
            # find the lowest resolution level using the transforms
            transform, low_res = max(
                (
                    (tr, layout)
                    for layout in attributes["multiscales"]["layout"]
                    if (tr := _get_transform({**attributes, **layout}))
                ),
                key=lambda x: min(math.hypot(x[0].a, x[0].b), math.hypot(x[0].d, x[0].e)),
                default=(None, attributes["multiscales"]["layout"][-1]),
            )

            # NOTE: assume `spatial:shape` and `spatial:transform` are provided
            # at the layout level (if not present at group level)
            if transform and (spatial_shape := low_res.get("spatial:shape")):
                height, width = spatial_shape[-2:]
                return _get_zoom(
                    tms=self.tms,
                    crs=self.crs,
                    width=width,
                    height=height,
                    bounds=array_bounds(height, width, transform),
                )

        if not self.transform:
            return self.tms.minzoom

        return self._maxzoom

    @cached_property
    def _maxzoom(self) -> int:
        """Return dataset maxzoom."""
        attributes = cast(dict[str, Any], self.input.attrs)

        conventions: list[dict] = attributes.get("zarr_conventions", [])
        if find_convention(conventions, MULTISCALE_CONVENTION_UUID):
            # NOTE: the layout order is not defined by the convention,
            # find the highest resolution level using the transforms
            transform, high_res = min(
                (
                    (tr, layout)
                    for layout in attributes["multiscales"]["layout"]
                    if (tr := _get_transform({**attributes, **layout}))
                ),
                key=lambda x: min(math.hypot(x[0].a, x[0].b), math.hypot(x[0].d, x[0].e)),
                default=(None, attributes["multiscales"]["layout"][0]),
            )

            # NOTE: assume `spatial:shape` and `spatial:transform` are provided
            # at the layout level (if not present at group level)
            if transform and (spatial_shape := high_res.get("spatial:shape")):
                height, width = spatial_shape[-2:]
                return _get_zoom(
                    tms=self.tms,
                    crs=self.crs,
                    width=width,
                    height=height,
                    bounds=array_bounds(height, width, transform),
                )

        # NOTE: By construction we know that if `self.transform` is set
        # self.bounds and self.crs are also comming from the zarr attributes.
        if self.transform:
            w = self.width
            h = self.height
            if not self.width or not self.height:
                w = round(
                    (self.bounds[2] - self.bounds[0])
                    / math.hypot(self.transform.a, self.transform.b)
                )
                h = round(
                    (self.bounds[3] - self.bounds[1])
                    / math.hypot(self.transform.d, self.transform.e)
                )

            dst_affine = self.transform
            tms_crs = self.tms.rasterio_crs
            if self.crs != tms_crs:
                dst_affine, _, _ = calculate_default_transform(
                    self.crs,
                    self.tms.rasterio_crs,
                    w,
                    h,
                    *self.bounds,
                )
            resolution = max(abs(dst_affine[0]), abs(dst_affine[4]))
            return self.tms.zoom_for_res(resolution)

        return self.tms.maxzoom

    @property
    def minzoom(self):
        """Return dataset minzoom."""
        warnings.warn(
            "Accessing minzoom directly is deprecated, use get_minzoom() instead.",
            DeprecationWarning,
        )
        return self._minzoom

    @property
    def maxzoom(self):
        """Return dataset maxzoom."""
        warnings.warn(
            "Accessing maxzoom directly is deprecated, use get_maxzoom() instead.",
            DeprecationWarning,
        )
        return self._maxzoom

    def parse_variable(
        self, variable: VariableType
    ) -> tuple[str | None, str, dict[str, Any]]:
        """Parse variable name into group, variable and options."""
        if isinstance(variable, str):
            variable = {"name": variable}

        var_name: str = variable["name"]
        group_name: str | None = None
        if self._group_var_sep in var_name:
            group_name, var_name = var_name.split(self._group_var_sep)[0:2]

        # NOTE: For now we only support the 'sel' option in variable notation
        opts = {"sel": variable["sel"]} if "sel" in variable else {}

        return group_name, var_name, opts

    def select_variable(
        self,
        variable_metadata: list[ArrayMetadata],
        *,
        # MultiScale Selection
        bounds: BBox | None = None,
        height: int | None = None,
        width: int | None = None,
        max_size: int | None = None,
        dst_crs: CRS | None = None,
        resampling_method: RIOResampling = "nearest",
    ) -> ArrayMetadata:
        """Return Array metadata for the selected variable."""
        if max_size and (width or height):
            warnings.warn(
                "'max_size' will be ignored with with 'height' and 'width' set.",
                UserWarning,
                stacklevel=2,
            )
            max_size = None

        # Default variable is the first one (hihhest resolution)
        variable = variable_metadata[0]
        if len(variable_metadata) == 1:
            # NOTE: Only one variable, return it
            return variable

        # NOTE: Select a Multiscale Layer based on output resolution
        if any([height, width, max_size]):
            transform = variable["transform"]
            layout_height = variable["height"]
            layout_width = variable["width"]
            crs = variable["crs"]

            target_res = get_target_resolution(
                input_crs=crs,
                output_crs=dst_crs,
                input_height=layout_height,
                input_width=layout_width,
                input_transform=transform,
                output_bounds=bounds,
                output_max_size=max_size,
                output_height=height,
                output_width=width,
            )

            variable = get_multiscale_level(
                variable_metadata, target_res, resampling_method
            )

        return variable


###############################################################################
#          AsyncGroupReader class for reading zarr AsyncGroup                 #
###############################################################################
@attr.s
class AsyncGroupReader(AsyncBaseReader, GroupMixin):
    """Rio-tiler GeoZarr Reader.

    A pure zarr-python async reader that accepts a zarr AsyncGroup (GeoZarr)

    Attributes:
        input: zarr AsyncGroup
        tms: TileMatrixSet for tile operations.

    """

    input: zarr.AsyncGroup = attr.ib()

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    crs: CRS = attr.ib(init=False)
    transform: Affine = attr.ib(init=False, default=None)

    # Group shape
    height: int = attr.ib(init=False, default=None)
    width: int = attr.ib(init=False, default=None)

    # Group bounds (calculated from shape + transform)
    bounds: BBox = attr.ib(init=False)

    _group_var_sep: str = ":"

    async def get_bounds(
        self,
        *,
        variables: Sequence[str] | str,
        crs: CRS = WGS84_CRS,
    ) -> BBox:  # noqa: C901
        """Get BBox for variables."""
        variables = cast_to_sequence(variables)

        async def _get_bounds(variable: str) -> BBox:
            group_name, variable_name, _ = self.parse_variable(variable)

            group_metadata = await self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            bounds_crs = group_metadata["crs"]
            bbox = group_metadata["bbox"]
            if not bounds_crs or not bbox:
                array_metadata = self.select_variable(arrays)
                bbox = array_bounds(
                    array_metadata["height"],
                    array_metadata["width"],
                    array_metadata["transform"],
                )
                bounds_crs = array_metadata["crs"]

            if bounds_crs != crs:
                return cast(
                    BBox, transform_bounds(bounds_crs, crs, *bbox, densify_pts=21)
                )

            return bbox

        bounds = await asyncio.gather(*(_get_bounds(variable) for variable in variables))
        minx, miny, maxx, maxy = zip(*bounds)
        return (min(minx), min(miny), max(maxx), max(maxy))

    async def get_minzoom(
        self,
        *,
        variables: Sequence[VariableType] | VariableType | None = None,
        **kwargs: Any,
    ) -> int:
        """Get minzoom for variables."""
        if not variables:
            return self._minzoom

        variables = cast_to_sequence(variables)

        async def _get_minzoom(variable: VariableType) -> int:
            group_name, variable_name, _ = self.parse_variable(variable)
            group_metadata = await self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            # Assume the last array is the lowest resolution
            array_metadata = arrays[-1]
            return _get_zoom(
                tms=self.tms,
                crs=array_metadata["crs"],
                width=array_metadata["width"],
                height=array_metadata["height"],
                bounds=array_bounds(
                    array_metadata["height"],
                    array_metadata["width"],
                    array_metadata["transform"],
                ),
            )

        zooms = await asyncio.gather(*(_get_minzoom(variable) for variable in variables))
        return min(zooms)

    async def get_maxzoom(
        self,
        *,
        variables: Sequence[VariableType] | VariableType | None = None,
        **kwargs: Any,
    ) -> int:
        """Get maxzoom for variables."""
        if not variables:
            return self._maxzoom

        variables = cast_to_sequence(variables)

        async def _get_maxzoom(variable: VariableType) -> int:
            group_name, variable_name, _ = self.parse_variable(variable)
            group_metadata = await self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            # Assume the first array is the highest resolution
            array_metadata = arrays[0]
            return _get_zoom(
                tms=self.tms,
                crs=array_metadata["crs"],
                width=array_metadata["width"],
                height=array_metadata["height"],
                bounds=array_bounds(
                    array_metadata["height"],
                    array_metadata["width"],
                    array_metadata["transform"],
                ),
            )

        zooms = await asyncio.gather(*(_get_maxzoom(variable) for variable in variables))
        return max(zooms)

    @alru_cache(
        maxsize=ZARR_METADATA_CACHE_MAXSIZE,
        ttl=ZARR_METADATA_CACHE_TTL or None,
        key=lambda obj: str(obj.input.store_path),
    )
    async def list_variables(self) -> list[VariableMetadata]:
        """List variables in the Zarr store."""
        variables: list[VariableMetadata] = []

        # 1. Check Root level group
        group_metadata = await self.get_group_metadata()

        # 2. Root has top level arrays
        # NOTE: By GeoZarr spec, if a group has top-level arrays, it won't have child groups.
        group_arrays = group_metadata["arrays"]
        if not group_arrays and (
            group_metadata["invalid_arrays"] or group_metadata["multiscale"]
        ):
            warnings.warn(
                f"No valid variables found in the root group ({group_metadata['invalid_arrays']} array(s) skipped).",
                UserWarning,
            )

        # NOTE: a multiscale root's children are its resolution levels, never scan them.
        if group_arrays or group_metadata["multiscale"]:
            variables.extend(
                [
                    {
                        "name": name,
                        "group": None,
                        "long_name": name,
                        # NOTE: arrays will have multiple entries for multiscale groups
                        # assume all arrays within a multiscale group are similar in structure
                        "dimensions": arrays[0]["dimensions"],
                        "selectable_dimensions": _selectable_dimensions(arrays[0]),
                        "dtype": arrays[0]["array"].dtype.name,
                        "valid_min": cast(dict, arrays[0]["array"].attrs).get(
                            "valid_min"
                        ),
                        "valid_max": cast(dict, arrays[0]["array"].attrs).get(
                            "valid_max"
                        ),
                        "multiscale": group_metadata["multiscale"],
                    }
                    for name, arrays in group_arrays.items()
                ]
            )

        # 3. Check children groups (up to `ZARR_MAX_CHILDREN_DEPTH` level)
        else:
            ms_groups: list[str] = []

            async for group_name, member in self.input.members(
                max_depth=ZARR_MAX_CHILDREN_DEPTH
                if ZARR_MAX_CHILDREN_DEPTH >= 0
                else None
            ):
                if any(
                    group_name == group or group_name.startswith(f"{group}/")
                    for group in ms_groups
                ):
                    continue

                # Check Children group for variables
                # NOTE: in Theory we don't need the `isinstance` check, but it's safer to keep it
                if isinstance(member, zarr.AsyncGroup):
                    group_metadata = await self.get_group_metadata(group_name)
                    is_multiscale = group_metadata["multiscale"]
                    if is_multiscale:
                        ms_groups.append(group_name)

                    if group_arrays := group_metadata["arrays"]:
                        variables.extend(
                            [
                                {
                                    "name": name,
                                    "group": group_name,
                                    "long_name": f"{group_name}{self._group_var_sep}{name}",
                                    # NOTE: arrays will have multiple entries for multiscale groups
                                    # assume all arrays within a multiscale group are similar in structure
                                    "dimensions": arrays[0]["dimensions"],
                                    "selectable_dimensions": _selectable_dimensions(
                                        arrays[0]
                                    ),
                                    "dtype": arrays[0]["array"].dtype.name,
                                    "valid_min": cast(dict, arrays[0]["array"].attrs).get(
                                        "valid_min"
                                    ),
                                    "valid_max": cast(dict, arrays[0]["array"].attrs).get(
                                        "valid_max"
                                    ),
                                    "multiscale": is_multiscale,
                                }
                                for name, arrays in group_arrays.items()
                            ]
                        )

        return variables

    # NOTE: cache shared by all readers, keyed by store location and group path.
    # Concurrent calls with the same key share a single in-flight task.
    @alru_cache(
        maxsize=ZARR_METADATA_CACHE_MAXSIZE,
        ttl=ZARR_METADATA_CACHE_TTL or None,
        key=lambda obj, group=None: (str(obj.input.store_path), group or "__root__"),
    )
    async def get_group_metadata(  # noqa: C901
        self,
        group: str | None = None,
    ) -> GroupMetadata:
        """Find arrays in a Zarr Group and extract metadata."""
        group = group or "__root__"
        g = self.input if group == "__root__" else await self.input.getitem(group)
        assert isinstance(g, zarr.AsyncGroup), (
            f"Group '{group}' not found in the Zarr store."
        )

        arrays: dict[str, list[ArrayMetadata]] = {}
        invalid_arrays = 0

        group_crs: CRS | None = None
        group_transform: Affine | None = None
        group_bbox: BBox | None = None
        group_coordinates: dict[str, Any] | None = None
        group_spatial_dims: list[str] | None = None

        array_crs: CRS | None = None
        array_transform: Affine | None = None
        array_coordinates: dict[str, Any] | None = None

        attributes = cast(dict[str, Any], g.attrs)
        conventions = attributes.get("zarr_conventions", [])

        # Top Level spatial/geo metadata
        # 1. Group level metadata (crs, transform)
        if find_convention(conventions, PROJ_CONVENTION_UUID):
            group_crs = _get_proj_crs(attributes)

        if find_convention(conventions, SPATIAL_CONVENTION_UUID):
            group_spatial_dims = attributes.get("spatial:dimensions")
            group_transform = _get_transform(attributes)
            group_bbox = attributes.get("spatial:bbox")

        if find_convention(conventions, COORDS_CONVENTION_UUID):
            # NOTE: `array` coordinates paths are relative to the group, make them
            # absolute (relative to the store root) so the array readers can resolve them.
            group_coordinates = {
                dim: {**coords, "path": "/" + posixpath.join(g.path, coords["path"])}
                if coords.get("type") == "array" and not coords["path"].startswith("/")
                else coords
                for dim, coords in attributes["coords:coordinates"].items()
            }

        # 2. Arrays Metadata
        # 2.1 Multiscale group handling
        if find_convention(conventions, MULTISCALE_CONVENTION_UUID):
            layouts = attributes["multiscales"]["layout"]

            async def _get_layout_arrays(
                layout: dict,
            ) -> tuple[dict[str, Any], list[zarr.AsyncArray], str | None]:
                asset = layout["asset"]
                node = await g.getitem(asset)
                if isinstance(node, zarr.AsyncGroup):
                    return (
                        cast(dict[str, Any], node.attrs),
                        [array async for array in node.array_values()],
                        None,
                    )

                # NOTE: `asset` can also reference an array, either within a level group
                # (e.g. `0/data`) or directly within the multiscale group (e.g. `0`, COG-style)
                # ref: https://github.com/zarr-conventions/multiscales#asset-path-syntax
                if parent := posixpath.dirname(asset):
                    level = cast(zarr.AsyncGroup, await g.getitem(parent))
                    return cast(dict[str, Any], level.attrs), [node], None

                # NOTE: COG-style, the array's parent is the multiscale group itself (already used as fallback).
                # All the levels are exposed as one variable named after the multiscale group
                # (or after the first layout asset for a root multiscale group).
                return {}, [node], posixpath.basename(g.path) or layouts[0]["asset"]

            # NOTE: fetch all the multiscale levels concurrently
            # (`gather` keeps the layout order)
            layouts_arrays = await asyncio.gather(
                *(_get_layout_arrays(layout) for layout in layouts)
            )

            for layout, (level_attributes, layout_arrays, level_variable_name) in zip(
                layouts, layouts_arrays, strict=True
            ):
                # NOTE: `proj` and `spatial` metadata only apply to direct children,
                # so each level group can (re-)declare them for its own arrays.
                # We resolve them from: array -> level group -> layout -> root group.
                # ref: https://github.com/zarr-conventions/multiscales#geospatial-data
                level_crs: CRS | None = None
                level_transform: Affine | None = None
                level_spatial_dims: list[str] | None = None
                level_conventions = level_attributes.get("zarr_conventions", [])
                if find_convention(level_conventions, PROJ_CONVENTION_UUID):
                    level_crs = _get_proj_crs(level_attributes)

                if find_convention(level_conventions, SPATIAL_CONVENTION_UUID):
                    level_spatial_dims = level_attributes.get("spatial:dimensions")
                    level_transform = _get_transform(level_attributes)

                # NOTE: layout items and arrays inherit `spatial:*` from their parent group
                # (e.g. `spatial:registration`), and can override them.
                # ref: https://github.com/zarr-conventions/spatial#inheritance-model
                layout_transform: Affine | None = level_transform or _get_transform(
                    {**attributes, **layout}
                )
                layout_spatial_dims = level_spatial_dims or layout.get(
                    "spatial:dimensions"
                )

                for array in layout_arrays:
                    array_crs = None
                    array_coordinates = None

                    # NOTE: skip non-data arrays
                    if array.ndim < 2:
                        warnings.warn(
                            f"`Array {array.name} has less than 2 dimensions, skipping."
                        )
                        continue

                    array_attributes = cast(dict[str, Any], array.attrs)
                    array_conventions = array_attributes.get("zarr_conventions", [])
                    if find_convention(array_conventions, PROJ_CONVENTION_UUID):
                        array_crs = _get_proj_crs(array_attributes)

                    # NOTE: `proj` only applies to direct children, so strictly the root
                    # (multiscale) group CRS doesn't apply to the level arrays. We still
                    # use it as fallback because the `spatial` convention multiscales example
                    # states that the "group-level `proj:code` defines the CRS for all resolution levels".
                    # ref: https://github.com/zarr-conventions/spatial#composability-with-multiscales
                    array_crs = array_crs or level_crs or group_crs
                    if not array_crs:
                        warnings.warn(
                            f"Could not determine CRS for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    # NOTE: Transform from the array, the level group or the multiscale layout
                    # For Multiscale arrays, the transform metadata doesn't have to be set at array metadata level (no convention)
                    array_transform = (
                        _get_transform({**level_attributes, **array_attributes})
                        or layout_transform
                    )
                    if not array_transform:
                        warnings.warn(
                            f"Could not determine transform for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    if find_convention(array_conventions, COORDS_CONVENTION_UUID):
                        array_coordinates = cast(
                            dict[str, Any], array_attributes["coords:coordinates"]
                        )

                    # NOTE: same as for the CRS, root (multiscale) group `spatial:dimensions`
                    # are used as fallback for the level arrays.
                    array_spatial_dims = (
                        array_attributes.get("spatial:dimensions")
                        or layout_spatial_dims
                        or group_spatial_dims
                        or []
                    )
                    if not array_spatial_dims:
                        warnings.warn(
                            f"`spatial:dimensions` not set for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    dims = getattr(array.metadata, "dimension_names", []) or []
                    if not dims:
                        warnings.warn(
                            f"`dimension_names` not set for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    y_dim_pos = dims.index(array_spatial_dims[0])
                    x_dim_pos = dims.index(array_spatial_dims[1])
                    height = array.shape[y_dim_pos]
                    width = array.shape[x_dim_pos]

                    variable_name = level_variable_name or array.name.split("/")[-1]
                    if variable_name not in arrays:
                        arrays[variable_name] = []

                    arrays[variable_name].append(
                        {
                            "array": array,
                            "crs": array_crs,
                            "height": height,
                            "width": width,
                            "transform": array_transform,
                            "dimensions": dims,
                            "spatial_dims": array_spatial_dims,
                            "coordinates": array_coordinates or group_coordinates,
                        }
                    )

            return {
                "crs": group_crs,
                "bbox": group_bbox,
                "transform": group_transform,
                "multiscale": True,
                "arrays": arrays,
                "invalid_arrays": invalid_arrays,
            }

        # 2.2 Non-multiscale arrays handling
        else:
            async for array in g.array_values():
                array_crs = None
                array_transform = None
                array_coordinates = None

                # NOTE: skip non-data arrays
                if array.ndim < 2:
                    warnings.warn(
                        f"`Array {array.name} has less than 2 dimensions, skipping."
                    )
                    continue

                array_attributes = cast(dict[str, Any], array.attrs)
                array_conventions = array_attributes.get("zarr_conventions", [])
                if find_convention(array_conventions, PROJ_CONVENTION_UUID):
                    array_crs = _get_proj_crs(array_attributes)

                if find_convention(array_conventions, SPATIAL_CONVENTION_UUID):
                    array_transform = _get_transform({**attributes, **array_attributes})

                if find_convention(array_conventions, COORDS_CONVENTION_UUID):
                    array_coordinates = cast(
                        dict[str, Any], array_attributes["coords:coordinates"]
                    )

                array_crs = array_crs or group_crs
                if not array_crs:
                    warnings.warn(
                        f"Could not determine CRS for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                array_transform = array_transform or group_transform
                if not array_transform:
                    warnings.warn(
                        f"Could not determine transform for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                array_spatial_dims = (
                    array_attributes.get("spatial:dimensions") or group_spatial_dims or []
                )
                if not array_spatial_dims:
                    warnings.warn(
                        f"`spatial:dimensions` not set for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                dims = getattr(array.metadata, "dimension_names", [])
                if not dims:
                    warnings.warn(
                        f"`dimension_names` not set for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                y_dim_pos = dims.index(array_spatial_dims[0])
                x_dim_pos = dims.index(array_spatial_dims[1])
                height = array.shape[y_dim_pos]
                width = array.shape[x_dim_pos]

                array_name = array.name.replace(f"{g.name}/", "").lstrip("/")
                arrays[array_name] = [
                    {
                        "array": array,
                        "crs": array_crs,
                        "height": height,
                        "width": width,
                        "transform": array_transform,
                        "dimensions": dims,
                        "spatial_dims": array_spatial_dims,
                        "coordinates": array_coordinates or group_coordinates,
                    }
                ]

            return {
                "crs": group_crs,
                "bbox": group_bbox,
                "transform": group_transform,
                "multiscale": False,
                "arrays": arrays,
                "invalid_arrays": invalid_arrays,
            }

    async def info(self) -> GeoZarrInfo:  # type: ignore[override]
        """Return Dataset's info.

        Returns:
            GeoZarrInfo: Dataset info.

        """
        availables_variables = await self.list_variables()

        attrs: dict[str, Any] = self.input.attrs or {}

        meta: dict[str, Any] = {
            "bounds": self.bounds,
            "crs": CRS_to_uri(self.crs) or self.crs.to_wkt(),
            # additional info (not in default model)
            "driver": "GeoZarr",
            "variables": availables_variables,
            "attributes": {
                k: (v.tolist() if isinstance(v, (numpy.ndarray, numpy.generic)) else v)
                for k, v in attrs.items()
            },
        }

        return GeoZarrInfo.model_validate(meta)

    async def statistics(  # type: ignore[override]
        self,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        categorical: bool = False,
        categories: list[float] | None = None,
        percentiles: list[int] | None = None,
        hist_options: dict | None = None,
        max_size: int | None = 1024,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> dict[str, BandStatistics]:
        """Return bands statistics from a dataset.

        Args:
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            categorical (bool): treat input data as categorical data. Defaults to False.
            categories (list of numbers, optional): list of categories to return value for.
            percentiles (list of numbers, optional): list of percentile values to calculate. Defaults to `[2, 98]`.
            hist_options (dict, optional): Options to forward to numpy.histogram function.
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio. Defaults to 1024.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            kwargs (optional): Additional options to forward to `self.preview`.

        Returns:
            dict[str, rio_tiler.models.BandStatistics]: bands statistics.

        """
        img = await self.preview(
            variables=variables,
            expression=expression,
            reduce=reduce,
            max_size=max_size,
            nodata=nodata,
            **kwargs,
        )

        return img.statistics(
            categorical=categorical,
            categories=categories,
            percentiles=percentiles,
            hist_options=hist_options,
        )

    async def tile(  # type: ignore[override]
        self,
        tile_x: int,
        tile_y: int,
        tile_z: int,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        tilesize: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Map tile from the Dataset.

        Args:
            tile_x (int): Tile's horizontal index.
            tile_y (int): Tile's vertical index.
            tile_z (int): Tile's zoom level index.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            tilesize (int, optional): Size of the tile in pixels. Defaults to None.
            nodata (NoData, optional): Nodata value to use. Defaults to None.
            reproject_method (WarpResampling, optional): Resampling method to use for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options to forward to `self.part`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and tile spatial info.

        """
        # NOTE: if the top level bbox doesn't exist this, should always return False
        if not self.tile_exists(tile_x, tile_y, tile_z):
            raise TileOutsideBounds(
                f"Tile(x={tile_x}, y={tile_y}, z={tile_z}) is outside bounds"
            )

        matrix = self.tms.matrix(tile_z)
        bbox = cast(
            BBox,
            self.tms.xy_bounds(Tile(x=tile_x, y=tile_y, z=tile_z)),
        )

        return await self.part(
            bbox,
            variables=variables,
            expression=expression,
            reduce=reduce,
            dst_crs=self.tms.rasterio_crs,
            bounds_crs=self.tms.rasterio_crs,
            max_size=None,
            height=tilesize or matrix.tileHeight,
            width=tilesize or matrix.tileWidth,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

    async def part(  # type: ignore[override]
        self,
        bbox: BBox,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        dst_crs: CRS | None = None,
        bounds_crs: CRS = WGS84_CRS,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Part of a Dataset.

        Args:
            bbox (tuple): Output bounds (left, bottom, right, top) in target crs.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to bounds_crs.
            bounds_crs (rasterio.crs.CRS, optional): CRS of the input bounds. Defaults to WGS84.
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options to forward to the underlying array reader.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        variables = cast_to_sequence(variables)

        bounds_crs = CRS.from_user_input(bounds_crs)
        dst_crs = CRS.from_user_input(dst_crs) if dst_crs else bounds_crs

        if bounds_crs != dst_crs:
            bbox = transform_bounds(bounds_crs, dst_crs, *bbox, densify_pts=21)

        async def _part(variable: VariableType) -> ImageData:
            group_name, variable_name, method_opts = self.parse_variable(variable)

            group_metadata = await self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            array_metadata = self.select_variable(
                arrays,
                bounds=bbox,
                max_size=max_size,
                height=height,
                width=width,
                dst_crs=dst_crs,
                resampling_method=resampling_method,
            )
            async with AsyncArrayReader(
                input=cast(zarr.AsyncArray, array_metadata["array"]),
                transform=array_metadata["transform"],
                crs=array_metadata["crs"],
                coordinates=array_metadata["coordinates"],
                spatial_dims=array_metadata["spatial_dims"],
                tms=self.tms,
            ) as src:
                return await src.part(
                    bbox,
                    dst_crs=dst_crs,
                    bounds_crs=dst_crs,
                    max_size=max_size,
                    height=height,
                    width=width,
                    nodata=nodata,
                    reproject_method=reproject_method,
                    resampling_method=resampling_method,
                    **{**kwargs, **method_opts},
                )

        img_stack = await asyncio.gather(*(_part(variable) for variable in variables))
        if len(img_stack) == 1:
            img = img_stack[0]
        else:
            # Stack variables along a new `variables` dimension
            img = ImageData.create_from_list(img_stack, stack_on_dim="variables")

            # NOTE: The band_descriptions property will have a `variables` entry with default values
            # defined by the `stack_on_dim` argument in `ImageData.create_from_list`
            # update the `variables` entry with the actual variable names
            # (band_descriptions is a list when stacking 2D data)
            var_names = [
                variable["name"] if isinstance(variable, dict) else variable
                for variable in variables
            ]
            if isinstance(img.band_descriptions, dict):
                img.band_descriptions["variables"] = var_names
            else:
                img.band_descriptions = var_names

        reduce = reduce or []
        for dim, func in reduce:
            img = img.reduce(dim, func)

        if expression:
            return img.apply_expression(expression)

        return img

    async def preview(  # type: ignore[override]
        self,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        dst_crs: CRS | None = None,
        max_size: int | None = 1024,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a preview of a Dataset.

        Args:
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to None (same as input).
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options to forward to the underlying array reader.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        variables = cast_to_sequence(variables)

        async def _preview(variable: VariableType) -> ImageData:
            group_name, variable_name, method_opts = self.parse_variable(variable)

            group_metadata = await self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            array_metadata = self.select_variable(
                arrays,
                max_size=max_size,
                height=height,
                width=width,
                dst_crs=dst_crs,
                resampling_method=resampling_method,
            )
            async with AsyncArrayReader(
                input=cast(zarr.AsyncArray, array_metadata["array"]),
                transform=array_metadata["transform"],
                crs=array_metadata["crs"],
                coordinates=array_metadata["coordinates"],
                spatial_dims=array_metadata["spatial_dims"],
                tms=self.tms,
            ) as src:
                return await src.preview(
                    max_size=max_size,
                    height=height,
                    width=width,
                    dst_crs=dst_crs,
                    nodata=nodata,
                    resampling_method=resampling_method,
                    reproject_method=reproject_method,
                    **{**kwargs, **method_opts},
                )

        img_stack = await asyncio.gather(*(_preview(variable) for variable in variables))
        if len(img_stack) == 1:
            img = img_stack[0]
        else:
            # Stack variables along a new `variables` dimension
            img = ImageData.create_from_list(img_stack, stack_on_dim="variables")

            # NOTE: The band_descriptions property will have a `variables` entry with default values
            # defined by the `stack_on_dim` argument in `ImageData.create_from_list`
            # update the `variables` entry with the actual variable names
            # (band_descriptions is a list when stacking 2D data)
            var_names = [
                variable["name"] if isinstance(variable, dict) else variable
                for variable in variables
            ]
            if isinstance(img.band_descriptions, dict):
                img.band_descriptions["variables"] = var_names
            else:
                img.band_descriptions = var_names

        reduce = reduce or []
        for dim, func in reduce:
            img = img.reduce(dim, func)

        if expression:
            return img.apply_expression(expression)

        return img

    async def point(  # type: ignore[override]
        self,
        lon: float,
        lat: float,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        coord_crs: CRS = WGS84_CRS,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> PointData:
        """Read a value from a Dataset.

        Args:
            lon (float): Longitude.
            lat (float): Latitude.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            coord_crs (rasterio.crs.CRS, optional): Coordinate Reference System of the input coords. Defaults to `epsg:4326`.
            nodata: (int or float, optional): Overwrite dataset internal nodata value. Defaults to `None`.
            kwargs (optional): Additional options to forward to the underlying array reader.

        Returns:
            rio_tiler.models.PointData: PointData instance with data, mask and spatial info.

        """
        variables = cast_to_sequence(variables)

        async def _point(variable: VariableType) -> PointData:
            group_name, variable_name, method_opts = self.parse_variable(variable)

            group_metadata = await self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            array_metadata = self.select_variable(arrays)
            async with AsyncArrayReader(
                input=cast(zarr.AsyncArray, array_metadata["array"]),
                transform=array_metadata["transform"],
                crs=array_metadata["crs"],
                coordinates=array_metadata["coordinates"],
                spatial_dims=array_metadata["spatial_dims"],
                tms=self.tms,
            ) as src:
                return await src.point(
                    lon,
                    lat,
                    coord_crs=coord_crs,
                    nodata=nodata,
                    **{**kwargs, **method_opts},
                )

        point_stack = await asyncio.gather(*(_point(variable) for variable in variables))
        if len(point_stack) == 1:
            pt = point_stack[0]
        else:
            # Stack variables along a new `variables` dimension
            pt = PointData.create_from_list(point_stack, stack_on_dim="variables")

            # NOTE: The band_descriptions property will have a `variables` entry with default values
            # defined by the `stack_on_dim` argument in `ImageData.create_from_list`
            # update the `variables` entry with the actual variable names
            # (band_descriptions is a list when stacking 2D data)
            var_names = [
                variable["name"] if isinstance(variable, dict) else variable
                for variable in variables
            ]
            if isinstance(pt.band_descriptions, dict):
                pt.band_descriptions["variables"] = var_names
            else:
                pt.band_descriptions = var_names

        reduce = reduce or []
        for dim, func in reduce:
            pt = pt.reduce(dim, func)

        if expression:
            return pt.apply_expression(expression)

        return pt

    async def feature(  # type: ignore[override]
        self,
        shape: dict,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        dst_crs: CRS | None = None,
        shape_crs: CRS = WGS84_CRS,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Dataset for a GeoJSON feature.

        Args:
            shape (dict): Valid GeoJSON feature.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to shape_crs.
            shape_crs (rasterio.crs.CRS, optional): Input geojson coordinate reference system. Defaults to `epsg:4326`.
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options forwarded to `self.part`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        shape = _validate_shape_input(shape)

        if not dst_crs:
            dst_crs = shape_crs

        # Get BBOX of the polygon
        bbox = featureBounds(shape)

        img = await self.part(
            bbox,
            variables=variables,
            dst_crs=dst_crs,
            bounds_crs=shape_crs,
            expression=expression,
            reduce=reduce,
            max_size=max_size,
            height=height,
            width=width,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

        if dst_crs != shape_crs:
            shape = transform_geom(shape_crs, dst_crs, shape)

        cutline_mask = (
            await run_sync(
                rasterize,
                [shape],
                out_shape=(img.height, img.width),
                transform=img.transform,
                all_touched=True,  # Mandatory for matching masks at different resolutions
                default_value=0,
                fill=1,
                dtype="uint8",
            )
        ).astype("bool")

        img.cutline_mask = cutline_mask
        img.array.mask = numpy.where(~cutline_mask, img.array.mask, True)

        return img


###############################################################################
#                 GroupReader class for reading zarr Group                   #
###############################################################################
@attr.s
class GroupReader(BaseReader, GroupMixin):
    """Rio-tiler Zarr.Group Reader.

    A pure zarr-python sync reader that accepts a zarr.Group (GeoZarr)

    Attributes:
        input: zarr Group
        tms: TileMatrixSet for tile operations.

    """

    input: zarr.Group = attr.ib()

    tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

    crs: CRS = attr.ib(init=False)
    transform: Affine = attr.ib(init=False, default=None)

    # Group shape
    height: int = attr.ib(init=False, default=None)
    width: int = attr.ib(init=False, default=None)

    # Group bounds (calculated from shape + transform)
    bounds: BBox = attr.ib(init=False)

    _group_var_sep: str = ":"

    def get_bounds(
        self,
        *,
        variables: Sequence[str] | str,
        crs: CRS = WGS84_CRS,
    ) -> BBox:  # noqa: C901
        """Get BBox for variables."""
        variables = cast_to_sequence(variables)

        def _get_bounds(variable: str) -> BBox:
            group_name, variable_name, _ = self.parse_variable(variable)

            group_metadata = self.get_group_metadata(group_name)
            array = group_metadata["arrays"].get(variable_name)
            if not array:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            bounds_crs = group_metadata["crs"]
            bbox = group_metadata["bbox"]
            if not bounds_crs or not bbox:
                array_metadata = self.select_variable(array)
                bbox = array_bounds(
                    array_metadata["height"],
                    array_metadata["width"],
                    array_metadata["transform"],
                )
                bounds_crs = array_metadata["crs"]

            if bounds_crs != crs:
                return cast(
                    BBox, transform_bounds(bounds_crs, crs, *bbox, densify_pts=21)
                )

            return bbox

        bounds = [_get_bounds(variable) for variable in variables]
        minx, miny, maxx, maxy = zip(*bounds)
        return (min(minx), min(miny), max(maxx), max(maxy))

    def get_minzoom(
        self,
        *,
        variables: Sequence[VariableType] | VariableType | None = None,
        **kwargs: Any,
    ) -> int:
        """Get minzoom for variables."""
        if not variables:
            return self._minzoom

        variables = cast_to_sequence(variables)

        def _get_minzoom(variable: VariableType) -> int:
            group_name, variable_name, _ = self.parse_variable(variable)
            group_metadata = self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            # Assume the last array is the lowest resolution
            array_metadata = arrays[-1]
            return _get_zoom(
                tms=self.tms,
                crs=array_metadata["crs"],
                width=array_metadata["width"],
                height=array_metadata["height"],
                bounds=array_bounds(
                    array_metadata["height"],
                    array_metadata["width"],
                    array_metadata["transform"],
                ),
            )

        zooms = [_get_minzoom(variable) for variable in variables]
        return min(zooms)

    def get_maxzoom(
        self,
        *,
        variables: Sequence[VariableType] | VariableType | None = None,
        **kwargs: Any,
    ) -> int:
        """Get maxzoom for variables."""
        if not variables:
            return self._maxzoom

        variables = cast_to_sequence(variables)

        def _get_maxzoom(variable: VariableType) -> int:
            group_name, variable_name, _ = self.parse_variable(variable)
            group_metadata = self.get_group_metadata(group_name)
            array = group_metadata["arrays"].get(variable_name)
            if not array:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            # Assume the first array is the highest resolution
            array_metadata = array[0]
            return _get_zoom(
                tms=self.tms,
                crs=array_metadata["crs"],
                width=array_metadata["width"],
                height=array_metadata["height"],
                bounds=array_bounds(
                    array_metadata["height"],
                    array_metadata["width"],
                    array_metadata["transform"],
                ),
            )

        zooms = [_get_maxzoom(variable) for variable in variables]
        return max(zooms)

    @cached(
        TTLCache(maxsize=ZARR_METADATA_CACHE_MAXSIZE, ttl=ZARR_METADATA_CACHE_TTL)
        if ZARR_METADATA_CACHE_TTL
        else LRUCache(maxsize=ZARR_METADATA_CACHE_MAXSIZE),
        key=lambda obj: str(obj.input.store_path),
        condition=Condition(),
    )
    def list_variables(self) -> list[VariableMetadata]:
        """List variables in the Zarr store."""
        variables: list[VariableMetadata] = []

        # 1. Check Root level group
        group_metadata = self.get_group_metadata()

        # 2. Root has top level arrays
        # NOTE: By GeoZarr spec, if a group has top-level arrays, it won't have child groups.
        group_arrays = group_metadata["arrays"]
        if not group_arrays and (
            group_metadata["invalid_arrays"] or group_metadata["multiscale"]
        ):
            warnings.warn(
                f"No valid variables found in the root group ({group_metadata['invalid_arrays']} array(s) skipped).",
                UserWarning,
            )

        # NOTE: a multiscale root's children are its resolution levels, never scan them.
        if group_arrays or group_metadata["multiscale"]:
            variables.extend(
                [
                    {
                        "name": name,
                        "group": None,
                        "long_name": name,
                        # NOTE: arrays will have multiple entries for multiscale groups
                        # assume all arrays within a multiscale group are similar in structure
                        "dimensions": arrays[0]["dimensions"],
                        "selectable_dimensions": _selectable_dimensions(arrays[0]),
                        "dtype": arrays[0]["array"].dtype.name,
                        "valid_min": cast(dict, arrays[0]["array"].attrs).get(
                            "valid_min"
                        ),
                        "valid_max": cast(dict, arrays[0]["array"].attrs).get(
                            "valid_max"
                        ),
                        "multiscale": group_metadata["multiscale"],
                    }
                    for name, arrays in group_arrays.items()
                ]
            )

        # 3. Check children groups (up to `ZARR_MAX_CHILDREN_DEPTH` level)
        else:
            ms_groups: list[str] = []

            for group_name, member in self.input.members(
                max_depth=ZARR_MAX_CHILDREN_DEPTH
                if ZARR_MAX_CHILDREN_DEPTH >= 0
                else None
            ):
                if any(
                    group_name == group or group_name.startswith(f"{group}/")
                    for group in ms_groups
                ):
                    continue

                # Check Children group for variables
                # NOTE: in Theory we don't need the `isinstance` check, but it's safer to keep it
                if isinstance(member, zarr.Group):
                    group_metadata = self.get_group_metadata(group_name)
                    is_multiscale = group_metadata["multiscale"]
                    if is_multiscale:
                        ms_groups.append(group_name)

                    if group_arrays := group_metadata["arrays"]:
                        variables.extend(
                            [
                                {
                                    "name": name,
                                    "group": group_name,
                                    "long_name": f"{group_name}{self._group_var_sep}{name}",
                                    # NOTE: arrays will have multiple entries for multiscale groups
                                    # assume all arrays within a multiscale group are similar in structure
                                    "dimensions": arrays[0]["dimensions"],
                                    "selectable_dimensions": _selectable_dimensions(
                                        arrays[0]
                                    ),
                                    "dtype": arrays[0]["array"].dtype.name,
                                    "valid_min": cast(dict, arrays[0]["array"].attrs).get(
                                        "valid_min"
                                    ),
                                    "valid_max": cast(dict, arrays[0]["array"].attrs).get(
                                        "valid_max"
                                    ),
                                    "multiscale": is_multiscale,
                                }
                                for name, arrays in group_arrays.items()
                            ]
                        )

        return variables

    # NOTE: cache shared by all readers, keyed by store location and group path.
    @cached(
        TTLCache(maxsize=ZARR_METADATA_CACHE_MAXSIZE, ttl=ZARR_METADATA_CACHE_TTL)
        if ZARR_METADATA_CACHE_TTL
        else LRUCache(maxsize=ZARR_METADATA_CACHE_MAXSIZE),
        key=lambda obj, group=None: (str(obj.input.store_path), group or "__root__"),
        condition=Condition(),
    )
    def get_group_metadata(  # noqa: C901
        self,
        group: str | None = None,
    ) -> GroupMetadata:
        """Find arrays in a Zarr Group and extract metadata."""
        group = group or "__root__"
        g = self.input if group == "__root__" else self.input[group]
        assert isinstance(g, zarr.Group), f"Group '{group}' not found in the Zarr store."

        arrays: dict[str, list[ArrayMetadata]] = {}
        invalid_arrays = 0

        group_crs: CRS | None = None
        group_transform: Affine | None = None
        group_bbox: BBox | None = None
        group_coordinates: dict[str, Any] | None = None
        group_spatial_dims: list[str] | None = None

        array_crs: CRS | None = None
        array_transform: Affine | None = None
        array_coordinates: dict[str, Any] | None = None

        attributes = cast(dict[str, Any], g.attrs)
        conventions = attributes.get("zarr_conventions", [])

        # Top Level spatial/geo metadata
        # 1. Group level metadata (crs, transform)
        if find_convention(conventions, PROJ_CONVENTION_UUID):
            group_crs = _get_proj_crs(attributes)

        if find_convention(conventions, SPATIAL_CONVENTION_UUID):
            group_spatial_dims = attributes.get("spatial:dimensions")
            group_transform = _get_transform(attributes)
            group_bbox = attributes.get("spatial:bbox")

        if find_convention(conventions, COORDS_CONVENTION_UUID):
            # NOTE: `array` coordinates paths are relative to the group, make them
            # absolute (relative to the store root) so the array readers can resolve them.
            group_coordinates = {
                dim: {**coords, "path": "/" + posixpath.join(g.path, coords["path"])}
                if coords.get("type") == "array" and not coords["path"].startswith("/")
                else coords
                for dim, coords in attributes["coords:coordinates"].items()
            }

        # 2. Arrays Metadata
        # 2.1 Multiscale group handling
        if find_convention(conventions, MULTISCALE_CONVENTION_UUID):
            layouts = attributes["multiscales"]["layout"]
            for layout in layouts:
                asset = layout["asset"]
                node = g[asset]
                level_variable_name: str | None = None
                level_attributes: dict[str, Any]
                layout_arrays: list[zarr.Array]
                if isinstance(node, zarr.Group):
                    level_attributes = cast(dict[str, Any], node.attrs.asdict())
                    layout_arrays = list(node.array_values())

                # NOTE: `asset` can also reference an array, either within a level group
                # (e.g. `0/data`) or directly within the multiscale group (e.g. `0`, COG-style)
                # ref: https://github.com/zarr-conventions/multiscales#asset-path-syntax
                elif parent := posixpath.dirname(asset):
                    level_attributes = cast(
                        dict[str, Any], cast(zarr.Group, g[parent]).attrs.asdict()
                    )
                    layout_arrays = [node]

                # NOTE: COG-style, the array's parent is the multiscale group itself (already used as fallback).
                # All the levels are exposed as one variable named after the multiscale group
                # (or after the first layout asset for a root multiscale group).
                else:
                    level_attributes = {}
                    layout_arrays = [node]
                    level_variable_name = (
                        posixpath.basename(g.path) or layouts[0]["asset"]
                    )

                # NOTE: `proj` and `spatial` metadata only apply to direct children,
                # so each level group can (re-)declare them for its own arrays.
                # We resolve them from: array -> level group -> layout -> root group.
                # ref: https://github.com/zarr-conventions/multiscales#geospatial-data
                level_crs: CRS | None = None
                level_transform: Affine | None = None
                level_spatial_dims: list[str] | None = None
                level_conventions = level_attributes.get("zarr_conventions", [])
                if find_convention(level_conventions, PROJ_CONVENTION_UUID):
                    level_crs = _get_proj_crs(level_attributes)

                if find_convention(level_conventions, SPATIAL_CONVENTION_UUID):
                    level_spatial_dims = level_attributes.get("spatial:dimensions")
                    level_transform = _get_transform(level_attributes)

                # NOTE: layout items and arrays inherit `spatial:*` from their parent group
                # (e.g. `spatial:registration`), and can override them.
                # ref: https://github.com/zarr-conventions/spatial#inheritance-model
                layout_transform: Affine | None = level_transform or _get_transform(
                    {**attributes, **layout}
                )
                layout_spatial_dims = level_spatial_dims or layout.get(
                    "spatial:dimensions"
                )

                for array in layout_arrays:
                    array_crs = None
                    array_coordinates = None

                    # NOTE: skip non-data arrays
                    if array.ndim < 2:
                        warnings.warn(
                            f"`Array {array.name} has less than 2 dimensions, skipping."
                        )
                        continue

                    array_attributes = cast(dict[str, Any], array.attrs)
                    array_conventions = array_attributes.get("zarr_conventions", [])
                    if find_convention(array_conventions, PROJ_CONVENTION_UUID):
                        array_crs = _get_proj_crs(array_attributes)

                    # NOTE: `proj` only applies to direct children, so strictly the root
                    # (multiscale) group CRS doesn't apply to the level arrays. We still
                    # use it as fallback because the `spatial` convention multiscales example
                    # states that the "group-level `proj:code` defines the CRS for all resolution levels".
                    # ref: https://github.com/zarr-conventions/spatial#composability-with-multiscales
                    array_crs = array_crs or level_crs or group_crs
                    if not array_crs:
                        warnings.warn(
                            f"Could not determine CRS for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    # NOTE: Transform from the array, the level group or the multiscale layout
                    # For Multiscale arrays, the transform metadata doesn't have to be set at array metadata level (no convention)
                    array_transform = (
                        _get_transform({**level_attributes, **array_attributes})
                        or layout_transform
                    )
                    if not array_transform:
                        warnings.warn(
                            f"Could not determine transform for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    if find_convention(array_conventions, COORDS_CONVENTION_UUID):
                        array_coordinates = cast(
                            dict[str, Any], array_attributes["coords:coordinates"]
                        )

                    # NOTE: same as for the CRS, root (multiscale) group `spatial:dimensions`
                    # are used as fallback for the level arrays.
                    array_spatial_dims = (
                        array_attributes.get("spatial:dimensions")
                        or layout_spatial_dims
                        or group_spatial_dims
                        or []
                    )
                    if not array_spatial_dims:
                        warnings.warn(
                            f"`spatial:dimensions` not set for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    dims = getattr(array.metadata, "dimension_names", []) or []
                    if not dims:
                        warnings.warn(
                            f"`dimension_names` not set for array {array.name}, skipping."
                        )
                        invalid_arrays += 1
                        continue

                    y_dim_pos = dims.index(array_spatial_dims[0])
                    x_dim_pos = dims.index(array_spatial_dims[1])
                    height = array.shape[y_dim_pos]
                    width = array.shape[x_dim_pos]

                    variable_name = level_variable_name or array.name.split("/")[-1]
                    if variable_name not in arrays:
                        arrays[variable_name] = []

                    arrays[variable_name].append(
                        {
                            "array": array,
                            "crs": array_crs,
                            "height": height,
                            "width": width,
                            "transform": array_transform,
                            "dimensions": dims,
                            "spatial_dims": array_spatial_dims,
                            "coordinates": array_coordinates or group_coordinates,
                        }
                    )

            return {
                "crs": group_crs,
                "bbox": group_bbox,
                "transform": group_transform,
                "multiscale": True,
                "arrays": arrays,
                "invalid_arrays": invalid_arrays,
            }

        # 2.2 Non-multiscale arrays handling
        else:
            for array in g.array_values():
                array_crs = None
                array_transform = None
                array_coordinates = None

                # NOTE: skip non-data arrays
                if array.ndim < 2:
                    warnings.warn(
                        f"`Array {array.name} has less than 2 dimensions, skipping."
                    )
                    continue

                array_attributes = cast(dict[str, Any], array.attrs)
                array_conventions = array_attributes.get("zarr_conventions", [])
                if find_convention(array_conventions, PROJ_CONVENTION_UUID):
                    array_crs = _get_proj_crs(array_attributes)

                if find_convention(array_conventions, SPATIAL_CONVENTION_UUID):
                    array_transform = _get_transform({**attributes, **array_attributes})

                if find_convention(array_conventions, COORDS_CONVENTION_UUID):
                    array_coordinates = cast(
                        dict[str, Any], array_attributes["coords:coordinates"]
                    )

                array_crs = array_crs or group_crs
                if not array_crs:
                    warnings.warn(
                        f"Could not determine CRS for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                array_transform = array_transform or group_transform
                if not array_transform:
                    warnings.warn(
                        f"Could not determine transform for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                array_spatial_dims = (
                    array_attributes.get("spatial:dimensions") or group_spatial_dims or []
                )
                if not array_spatial_dims:
                    warnings.warn(
                        f"`spatial:dimensions` not set for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                dims = getattr(array.metadata, "dimension_names", [])
                if not dims:
                    warnings.warn(
                        f"`dimension_names` not set for array {array.name}, skipping."
                    )
                    invalid_arrays += 1
                    continue

                y_dim_pos = dims.index(array_spatial_dims[0])
                x_dim_pos = dims.index(array_spatial_dims[1])
                height = array.shape[y_dim_pos]
                width = array.shape[x_dim_pos]

                array_name = array.name.replace(f"{g.name}/", "").lstrip("/")
                arrays[array_name] = [
                    {
                        "array": array,
                        "crs": array_crs,
                        "height": height,
                        "width": width,
                        "transform": array_transform,
                        "dimensions": dims,
                        "spatial_dims": array_spatial_dims,
                        "coordinates": array_coordinates or group_coordinates,
                    }
                ]

            return {
                "crs": group_crs,
                "bbox": group_bbox,
                "transform": group_transform,
                "multiscale": False,
                "arrays": arrays,
                "invalid_arrays": invalid_arrays,
            }

    def info(self) -> GeoZarrInfo:  # type: ignore[override]
        """Return Dataset's info.

        Returns:
            GeoZarrInfo: Dataset info.

        """
        availables_variables = self.list_variables()

        attrs: dict[str, Any] = cast(dict[str, Any], self.input.attrs or {})

        meta: dict[str, Any] = {
            "bounds": self.bounds,
            "crs": CRS_to_uri(self.crs) or self.crs.to_wkt(),
            # additional info (not in default model)
            "driver": "GeoZarr",
            "variables": availables_variables,
            "attributes": {
                k: (v.tolist() if isinstance(v, (numpy.ndarray, numpy.generic)) else v)
                for k, v in attrs.items()
            },
        }

        return GeoZarrInfo.model_validate(meta)

    def statistics(  # type: ignore[override]
        self,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        categorical: bool = False,
        categories: list[float] | None = None,
        percentiles: list[int] | None = None,
        hist_options: dict | None = None,
        max_size: int | None = 1024,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> dict[str, BandStatistics]:
        """Return bands statistics from a dataset.

        Args:
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            categorical (bool): treat input data as categorical data. Defaults to False.
            categories (list of numbers, optional): list of categories to return value for.
            percentiles (list of numbers, optional): list of percentile values to calculate. Defaults to `[2, 98]`.
            hist_options (dict, optional): Options to forward to numpy.histogram function.
            max_size (int, optional): Limit the size of the longest dimension of the dataset read, respecting bounds X/Y aspect ratio. Defaults to 1024.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            kwargs (optional): Additional options to forward to `self.preview`.

        Returns:
            dict[str, rio_tiler.models.BandStatistics]: bands statistics.

        """
        img = self.preview(
            variables=variables,
            expression=expression,
            reduce=reduce,
            max_size=max_size,
            nodata=nodata,
            **kwargs,
        )

        return img.statistics(
            categorical=categorical,
            categories=categories,
            percentiles=percentiles,
            hist_options=hist_options,
        )

    def tile(  # type: ignore[override]
        self,
        tile_x: int,
        tile_y: int,
        tile_z: int,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        tilesize: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Map tile from the Dataset.

        Args:
            tile_x (int): Tile's horizontal index.
            tile_y (int): Tile's vertical index.
            tile_z (int): Tile's zoom level index.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            tilesize (int, optional): Size of the tile in pixels. Defaults to None.
            nodata (NoData, optional): Nodata value to use. Defaults to None.
            reproject_method (WarpResampling, optional): Resampling method to use for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options to forward to `self.part`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and tile spatial info.

        """
        # NOTE: if the top level bbox doesn't exist this, should always return False
        if not self.tile_exists(tile_x, tile_y, tile_z):
            raise TileOutsideBounds(
                f"Tile(x={tile_x}, y={tile_y}, z={tile_z}) is outside bounds"
            )

        matrix = self.tms.matrix(tile_z)
        bbox = cast(
            BBox,
            self.tms.xy_bounds(Tile(x=tile_x, y=tile_y, z=tile_z)),
        )

        return self.part(
            bbox,
            variables=variables,
            expression=expression,
            reduce=reduce,
            dst_crs=self.tms.rasterio_crs,
            bounds_crs=self.tms.rasterio_crs,
            max_size=None,
            height=tilesize or matrix.tileHeight,
            width=tilesize or matrix.tileWidth,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
            **kwargs,
        )

    def part(  # type: ignore[override]
        self,
        bbox: BBox,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        dst_crs: CRS | None = None,
        bounds_crs: CRS = WGS84_CRS,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Part of a Dataset.

        Args:
            bbox (tuple): Output bounds (left, bottom, right, top) in target crs.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to bounds_crs.
            bounds_crs (rasterio.crs.CRS, optional): CRS of the input bounds. Defaults to WGS84.
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options to forward to the underlying array reader.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        variables = cast_to_sequence(variables)

        bounds_crs = CRS.from_user_input(bounds_crs)
        dst_crs = CRS.from_user_input(dst_crs) if dst_crs else bounds_crs

        if bounds_crs != dst_crs:
            bbox = transform_bounds(bounds_crs, dst_crs, *bbox, densify_pts=21)

        def _part(variable: VariableType) -> ImageData:
            group_name, variable_name, method_opts = self.parse_variable(variable)

            group_metadata = self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            array_metadata = self.select_variable(
                arrays,
                bounds=bbox,
                max_size=max_size,
                height=height,
                width=width,
                dst_crs=dst_crs,
                resampling_method=resampling_method,
            )
            with ArrayReader(
                input=cast(zarr.Array, array_metadata["array"]),
                transform=array_metadata["transform"],
                crs=array_metadata["crs"],
                coordinates=array_metadata["coordinates"],
                spatial_dims=array_metadata["spatial_dims"],
                tms=self.tms,
            ) as src:
                return src.part(
                    bbox,
                    dst_crs=dst_crs,
                    bounds_crs=dst_crs,
                    max_size=max_size,
                    height=height,
                    width=width,
                    nodata=nodata,
                    reproject_method=reproject_method,
                    resampling_method=resampling_method,
                    **{**kwargs, **method_opts},
                )

        img_stack = [_part(variable) for variable in variables]
        if len(img_stack) == 1:
            img = img_stack[0]
        else:
            # Stack variables along a new `variables` dimension
            img = ImageData.create_from_list(img_stack, stack_on_dim="variables")

            # NOTE: The band_descriptions property will have a `variables` entry with default values
            # defined by the `stack_on_dim` argument in `ImageData.create_from_list`
            # update the `variables` entry with the actual variable names
            # (band_descriptions is a list when stacking 2D data)
            var_names = [
                variable["name"] if isinstance(variable, dict) else variable
                for variable in variables
            ]
            if isinstance(img.band_descriptions, dict):
                img.band_descriptions["variables"] = var_names
            else:
                img.band_descriptions = var_names

        reduce = reduce or []
        for dim, func in reduce:
            img = img.reduce(dim, func)

        if expression:
            return img.apply_expression(expression)

        return img

    def preview(  # type: ignore[override]
        self,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        dst_crs: CRS | None = None,
        max_size: int | None = 1024,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        resampling_method: RIOResampling = "nearest",
        reproject_method: WarpResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a preview of a Dataset.

        Args:
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to None (same as input).
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options to forward to the underlying array reader.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        variables = cast_to_sequence(variables)

        def _preview(variable: VariableType) -> ImageData:
            group_name, variable_name, method_opts = self.parse_variable(variable)

            group_metadata = self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            array_metadata = self.select_variable(
                arrays,
                max_size=max_size,
                height=height,
                width=width,
                dst_crs=dst_crs,
                resampling_method=resampling_method,
            )
            with ArrayReader(
                input=cast(zarr.Array, array_metadata["array"]),
                transform=array_metadata["transform"],
                crs=array_metadata["crs"],
                coordinates=array_metadata["coordinates"],
                spatial_dims=array_metadata["spatial_dims"],
                tms=self.tms,
            ) as src:
                return src.preview(
                    max_size=max_size,
                    height=height,
                    width=width,
                    dst_crs=dst_crs,
                    nodata=nodata,
                    resampling_method=resampling_method,
                    reproject_method=reproject_method,
                    **{**kwargs, **method_opts},
                )

        img_stack = [_preview(variable) for variable in variables]
        if len(img_stack) == 1:
            img = img_stack[0]
        else:
            # Stack variables along a new `variables` dimension
            img = ImageData.create_from_list(img_stack, stack_on_dim="variables")

            # NOTE: The band_descriptions property will have a `variables` entry with default values
            # defined by the `stack_on_dim` argument in `ImageData.create_from_list`
            # update the `variables` entry with the actual variable names
            # (band_descriptions is a list when stacking 2D data)
            var_names = [
                variable["name"] if isinstance(variable, dict) else variable
                for variable in variables
            ]
            if isinstance(img.band_descriptions, dict):
                img.band_descriptions["variables"] = var_names
            else:
                img.band_descriptions = var_names

        reduce = reduce or []
        for dim, func in reduce:
            img = img.reduce(dim, func)

        if expression:
            return img.apply_expression(expression)

        return img

    def point(  # type: ignore[override]
        self,
        lon: float,
        lat: float,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        coord_crs: CRS = WGS84_CRS,
        nodata: NoData | None = None,
        **kwargs: Any,
    ) -> PointData:
        """Read a value from a Dataset.

        Args:
            lon (float): Longitude.
            lat (float): Latitude.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            coord_crs (rasterio.crs.CRS, optional): Coordinate Reference System of the input coords. Defaults to `epsg:4326`.
            nodata: (int or float, optional): Overwrite dataset internal nodata value. Defaults to `None`.
            kwargs (optional): Additional options to forward to the underlying array reader.

        Returns:
            rio_tiler.models.PointData: PointData instance with data, mask and spatial info.

        """
        variables = cast_to_sequence(variables)

        def _point(variable: VariableType) -> PointData:
            group_name, variable_name, method_opts = self.parse_variable(variable)

            group_metadata = self.get_group_metadata(group_name)
            arrays = group_metadata["arrays"].get(variable_name)
            if not arrays:
                raise ValueError(
                    f"Variable '{variable_name}' not found in '{group_name}' group."
                )

            array_metadata = self.select_variable(arrays)
            with ArrayReader(
                input=cast(zarr.Array, array_metadata["array"]),
                transform=array_metadata["transform"],
                crs=array_metadata["crs"],
                coordinates=array_metadata["coordinates"],
                spatial_dims=array_metadata["spatial_dims"],
                tms=self.tms,
            ) as src:
                return src.point(
                    lon,
                    lat,
                    coord_crs=coord_crs,
                    nodata=nodata,
                    **{**kwargs, **method_opts},
                )

        point_stack = [_point(variable) for variable in variables]
        if len(point_stack) == 1:
            pt = point_stack[0]
        else:
            # Stack variables along a new `variables` dimension
            pt = PointData.create_from_list(point_stack, stack_on_dim="variables")

            # NOTE: The band_descriptions property will have a `variables` entry with default values
            # defined by the `stack_on_dim` argument in `ImageData.create_from_list`
            # update the `variables` entry with the actual variable names
            # (band_descriptions is a list when stacking 2D data)
            var_names = [
                variable["name"] if isinstance(variable, dict) else variable
                for variable in variables
            ]
            if isinstance(pt.band_descriptions, dict):
                pt.band_descriptions["variables"] = var_names
            else:
                pt.band_descriptions = var_names

        reduce = reduce or []
        for dim, func in reduce:
            pt = pt.reduce(dim, func)

        if expression:
            return pt.apply_expression(expression)

        return pt

    def feature(  # type: ignore[override]
        self,
        shape: dict,
        *,
        variables: Sequence[VariableType] | VariableType,
        expression: str | None = None,
        reduce: ReduceOps | None = None,
        dst_crs: CRS | None = None,
        shape_crs: CRS = WGS84_CRS,
        max_size: int | None = None,
        height: int | None = None,
        width: int | None = None,
        nodata: NoData | None = None,
        reproject_method: WarpResampling = "nearest",
        resampling_method: RIOResampling = "nearest",
        **kwargs: Any,
    ) -> ImageData:
        """Read a Dataset for a GeoJSON feature.

        Args:
            shape (dict): Valid GeoJSON feature.
            variables (str, VariableWithOptions or a sequence of them): Variables to read, either as names or as `{"name": ..., "sel": [...]}` dicts for per-variable selection.
            expression (str, optional): rio-tiler expression (e.g. b1/b2+b3).
            reduce (list of tuple, optional): List of reduction operations to apply on the data. Each tuple should contain the name of the reduced dimension and a callable function. Defaults to None.
            dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system. Defaults to shape_crs.
            shape_crs (rasterio.crs.CRS, optional): Input geojson coordinate reference system. Defaults to `epsg:4326`.
            max_size (int, optional): Limit the size of the longest dimension.
            height (int, optional): Output height of the array.
            width (int, optional): Output width of the array.
            nodata (int or float, optional): Overwrite dataset internal nodata value.
            reproject_method (str, optional): Resampling method for reprojection. Defaults to "nearest".
            resampling_method (RIOResampling, optional): Resampling method for array read. Defaults to `nearest`.
            kwargs (optional): Additional options forwarded to `self.part`.

        Returns:
            rio_tiler.models.ImageData: ImageData instance with data, mask and input spatial info.

        """
        shape = _validate_shape_input(shape)

        if not dst_crs:
            dst_crs = shape_crs

        # Get BBOX of the polygon
        bbox = featureBounds(shape)

        img = self.part(
            bbox,
            variables=variables,
            dst_crs=dst_crs,
            bounds_crs=shape_crs,
            expression=expression,
            reduce=reduce,
            max_size=max_size,
            height=height,
            width=width,
            nodata=nodata,
            reproject_method=reproject_method,
            resampling_method=resampling_method,
        )

        if dst_crs != shape_crs:
            shape = transform_geom(shape_crs, dst_crs, shape)

        cutline_mask = rasterize(
            [shape],
            out_shape=(img.height, img.width),
            transform=img.transform,
            all_touched=True,  # Mandatory for matching masks at different resolutions
            default_value=0,
            fill=1,
            dtype="uint8",
        ).astype("bool")

        img.cutline_mask = cutline_mask
        img.array.mask = numpy.where(~cutline_mask, img.array.mask, True)

        return img


# TODO: remove in 10.0
Reader = AsyncArrayReader
GeoZarrReader = AsyncGroupReader
