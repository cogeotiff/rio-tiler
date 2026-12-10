"""rio-tiler models."""

import itertools
import re
import warnings
from collections.abc import Callable, Sequence
from typing import Any, Literal, Self, cast

import attr
import numpy
import rasterio
from affine import Affine
from color_operations import parse_operations, scale_dtype, to_math_type
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict
from rasterio.coords import BoundingBox
from rasterio.crs import CRS
from rasterio.dtypes import dtype_ranges
from rasterio.enums import ColorInterp, Resampling
from rasterio.errors import NotGeoreferencedWarning
from rasterio.features import rasterize
from rasterio.io import MemoryFile
from rasterio.plot import reshape_as_image
from rasterio.transform import array_bounds, from_bounds
from rasterio.warp import calculate_default_transform, reproject, transform_geom

from rio_tiler.colormap import apply_cmap
from rio_tiler.constants import MAX_ARRAY_SIZE, WGS84_CRS
from rio_tiler.errors import (
    InvalidDatatypeWarning,
    InvalidPointDataError,
    MaxArraySizeError,
)
from rio_tiler.expression import (
    apply_expression,
    get_expression_blocks,
    validate_expression,
)
from rio_tiler.types import (
    BBox,
    ColorMapType,
    GDALColorMapType,
    IntervalTuple,
    NoData,
    RIOResampling,
    WarpResampling,
)
from rio_tiler.utils import (
    _validate_shape_input,
    get_array_statistics,
    linear_rescale,
    non_alpha_indexes,
    render,
    resize_array,
    window_from_bounds,
)


class Bounds(BaseModel):
    """Dataset Bounding box"""

    bounds: BBox
    crs: str


class Info(Bounds):
    """Dataset Info."""

    band_metadata: list[tuple[str, dict]]
    band_descriptions: list[tuple[str, str]]
    dtype: str
    nodata_type: Literal["Alpha", "Mask", "Internal", "Nodata", "None"]
    colorinterp: list[str] | None = None
    scales: list[float] | None = None
    offsets: list[float] | None = None
    colormap: GDALColorMapType | None = None

    model_config = ConfigDict(extra="allow")


class GeoZarrInfo(Bounds):
    """GeoZarr Info."""

    driver: str
    variables: list[dict[str, Any]]
    attributes: dict[str, Any]

    model_config = ConfigDict(extra="allow")


class BandStatistics(BaseModel):
    """Band statistics"""

    min: float
    max: float
    mean: float
    count: float
    sum: float
    std: float
    median: float
    majority: float
    minority: float
    unique: float
    histogram: list[list[float | int]]
    valid_percent: float
    masked_pixels: float
    valid_pixels: float
    description: str

    model_config = ConfigDict(extra="allow")


def to_coordsbbox(bbox) -> BoundingBox | None:
    """Convert bbox to CoordsBbox nameTuple."""
    return BoundingBox(*bbox) if bbox else None


def rescale_image(
    array: numpy.ma.MaskedArray,
    in_range: Sequence[IntervalTuple],
    out_range: Sequence[IntervalTuple] = ((0, 255),),
    out_dtype: str | numpy.number = "uint8",
) -> numpy.ma.MaskedArray:
    """Rescale image data in-place."""
    if len(array.shape) < 3:
        array = numpy.expand_dims(array, axis=0)  # type: ignore [assignment]

    nbands = array.shape[0]

    if len(in_range) != nbands:
        in_range = ((in_range[0]),) * nbands

    if len(out_range) != nbands:
        out_range = ((out_range[0]),) * nbands

    for bdx in range(nbands):
        array.data[bdx] = numpy.where(
            ~array.mask[bdx],  # type: ignore [call-overload]
            linear_rescale(
                array.data[bdx], in_range=in_range[bdx], out_range=out_range[bdx]
            ),
            0,
        )

    return array.astype(out_dtype)  # type: ignore [return-value]


def to_masked(array: numpy.ndarray) -> numpy.ma.MaskedArray:
    """Makes sure we have a MaskedArray."""
    if not numpy.ma.isarray(array):
        array = numpy.ma.asarray(array)

    array = cast(numpy.ma.MaskedArray, array)
    # when a masked array is totally valid, the mask is set to numpy.ma.nomask
    # https://numpy.org/doc/stable/reference/maskedarray.baseclass.html#numpy.ma.nomask
    # doing `array.mask = False` force the creation of the mask array
    if not array.mask.shape:
        array.mask = False

    return array


def _reduce_band_metadata(
    meta: list[str] | dict[str, list[str]],
    dim: str,
    dims: list[str],
) -> list[str] | dict[str, list[str]] | None:
    """Remove `dim` from band metadata, `dims` being the remaining non-spatial dimensions.

    Returns None when the metadata should be set to the default values.
    """
    if not isinstance(meta, dict) or not dims:
        return None

    meta = {d: v for d, v in meta.items() if d != dim}
    if len(dims) == 1:
        return meta[dims[0]]

    return meta


@attr.s
class PointData:
    """Point Data class.

    Attributes:
        array (numpy.ma.MaskedArray): pixel values.
        dimensions (list[str]): list of dimension names corresponding to the array.
        band_names (list or dict, optional): name of each band. Defaults to `["b1", "b2", "b3"]` for 3 bands image.
        band_descriptions (list or dict, optional): description of each band. Defaults to `["b1", "b2", "b3"]` for 3 bands image.
        coordinates (tuple): Point's coordinates.
        crs (rasterio.crs.CRS, optional): Coordinates Reference System of the bounds.
        assets (list, optional): list of assets used to construct the data values.
        metadata (dict, optional): Additional metadata. Defaults to `{}`.
        nodata (NoData, optional): nodata value for the data.
        pixel_location (tuple, optional): Pixel location (row, column) within the original dataset.

    Note: `coordinates`, `crs` and `pixel_location` are read-only after creation.
    Create a new `PointData` to change them.

    """

    array: numpy.ma.MaskedArray = attr.ib(converter=to_masked)
    dimensions: list[str] = attr.ib(kw_only=True)
    band_names: list[str] | dict[str, list[str]] = attr.ib(kw_only=True)
    band_descriptions: list[str] | dict[str, list[str]] = attr.ib(kw_only=True)
    coordinates: tuple[float, float] | None = attr.ib(
        default=None, kw_only=True, on_setattr=attr.setters.frozen
    )
    crs: CRS | None = attr.ib(default=None, kw_only=True, on_setattr=attr.setters.frozen)
    assets: list | None = attr.ib(default=None, kw_only=True)
    metadata: dict | None = attr.ib(factory=dict, kw_only=True)
    nodata: NoData | None = attr.ib(default=None, kw_only=True)
    pixel_location: tuple[float | int, float | int] | None = attr.ib(
        default=None, kw_only=True, on_setattr=attr.setters.frozen
    )

    @array.validator
    def _validate_data(self, attribute, value):
        """PointsData data has to be at least a 1d array."""
        if len(value.shape) < 1:
            raise ValueError("PointsData data has to be at least a 1D array")

    @coordinates.validator
    def _validate_coordinates(self, attribute, value):
        """coordinates has to be a 2d list."""
        if value and not len(value) == 2:
            raise ValueError("Coordinates data has to be a 2d list")

    @dimensions.default
    def _default_dimensions(self):
        """Return default dimensions based on the array shape."""
        if self.is_nd:
            return [f"{ix + 1}d" for ix in range(len(self.array.shape))]

        return ["b"]

    @band_names.default
    def _default_band_names(self):
        if self.is_nd:
            return {
                d: [f"{d}{ix + 1}" for ix in list(range(idx))]
                for d, idx in zip(self.dimensions, self.array.shape)
            }

        return [f"{self.dimensions[0]}{ix + 1}" for ix in range(self.array.shape[0])]

    @band_descriptions.default
    def _default_band_descriptions(self):
        if self.is_nd:
            return {
                d: [f"{d}{ix + 1}" for ix in list(range(idx))]
                for d, idx in zip(self.dimensions, self.array.shape)
            }

        return [f"{self.dimensions[0]}{ix + 1}" for ix in range(self.array.shape[0])]

    def __attrs_post_init__(self):
        """Validate N-D metadata."""
        if self.is_nd:
            assert isinstance(self.band_names, dict), (
                "For Multi-dimensional arrays, band_names should be a dict."
            )
            assert isinstance(self.band_descriptions, dict), (
                "For Multi-dimensional arrays, band_descriptions should be a dict."
            )
            assert len(self.dimensions) == self.array.ndim, (
                "Dimensions should match the array shape."
            )
            assert len(self.band_descriptions) == len(self.array.shape), (
                "Band descriptions should match the array shape."
            )
            assert len(self.band_names) == len(self.array.shape), (
                "Band names should match the array shape."
            )

        else:
            assert len(self.dimensions) == 1, "Dimensions should match the array shape."
            assert len(self.band_descriptions) == self.array.shape[0], (
                "Band descriptions should match the array shape."
            )
            assert len(self.band_names) == self.array.shape[0], (
                "Band names should match the array shape."
            )

    @property
    def is_nd(self) -> bool:
        """Return True if the data has more than one (band) dimension."""
        return self.array.ndim > 1

    @property
    def data(self) -> numpy.ndarray:
        """Return data part of the masked array."""
        return self.array.data

    @property
    def _mask(self):
        """Return `inverted/merged` mask from data array."""
        return numpy.array([numpy.logical_and.reduce(~self.array.mask.ravel())])

    @property
    def mask(self) -> numpy.ndarray:
        """Return Mask in form of rasterio dataset mask."""
        minv, maxv = dtype_ranges[str(self.array.dtype)]
        return numpy.where(self._mask, maxv, minv).astype(self.array.dtype)

    def __iter__(self):
        """Allow for variable expansion."""
        for i in self.array.data:
            yield i

    @classmethod
    def create_from_list(
        cls,
        data: Sequence["PointData"],
        stack_on_dim: str | None = None,
    ) -> "PointData":
        """Create PointData from a sequence of PointsData objects.

        Args:
            data (sequence): sequence of PointData.
            stack_on_dim (str, optional): Stack the data along a new leading dimension with this name, instead of concatenating them along the first dimension.

        """
        if not data:
            raise InvalidPointDataError("Empty PointData list.")

        if len(data) == 1 and not stack_on_dim:
            return data[0]

        if stack_on_dim:
            if stack_on_dim in data[0].dimensions:
                raise InvalidPointDataError(
                    f"Dimension '{stack_on_dim}' already exists in {data[0].dimensions}."
                )

            if any(
                pt.dimensions != data[0].dimensions
                or pt.array.shape != data[0].array.shape
                for pt in data
            ):
                raise InvalidPointDataError(
                    "Cannot stack PointData with different dimensions or shapes."
                )

        elif any(pt.is_nd for pt in data):
            raise InvalidPointDataError(
                "Cannot concatenate N-D PointData, only 1D (bands) data is supported."
            )

        # validate coordinates
        if all(pt.coordinates or pt.crs or None for pt in data):
            lon, lat, crs = zip(*[(*(pt.coordinates or []), pt.crs) for pt in data])
            if len(set(lon)) > 1 or len(set(lat)) > 1 or len(set(crs)) > 1:
                raise InvalidPointDataError(
                    "Cannot concatenate points with different coordinates/CRS."
                )

        assets = list(
            dict.fromkeys(
                itertools.chain.from_iterable([pt.assets for pt in data if pt.assets])
            )
        )

        band_names: list[str] | dict[str, list[str]]
        band_descriptions: list[str] | dict[str, list[str]]

        # 2D data (single `b` band) are stacked directly on the new dimension
        if stack_on_dim and all(
            pt.dimensions[0] == "b" and pt.array.shape == (1,) for pt in data
        ):
            arr = numpy.ma.concatenate([pt.array for pt in data])
            dimensions = [stack_on_dim]
            band_names = [f"{stack_on_dim}{ix + 1}" for ix in range(len(data))]
            band_descriptions = band_names.copy()

        # 3D data (or higher) are stacked along the new dimension
        elif stack_on_dim:
            arr = numpy.ma.stack([pt.array for pt in data])
            dimensions = [stack_on_dim, *data[0].dimensions]

            # 1D data have list band_names/band_descriptions for the first dimension
            labels = [f"{stack_on_dim}{ix + 1}" for ix in range(len(data))]
            band_names = {
                stack_on_dim: labels,
                **(
                    data[0].band_names
                    if isinstance(data[0].band_names, dict)
                    else {data[0].dimensions[0]: data[0].band_names}
                ),
            }
            band_descriptions = {
                stack_on_dim: labels,
                **(
                    data[0].band_descriptions
                    if isinstance(data[0].band_descriptions, dict)
                    else {data[0].dimensions[0]: data[0].band_descriptions}
                ),
            }

        # If no stacking dimension is provided, concatenate along the existing dimensions
        else:
            arr = numpy.ma.concatenate([pt.array for pt in data])
            dimensions = data[0].dimensions

            band_names = list(
                itertools.chain.from_iterable(
                    [pt.band_names for pt in data if pt.band_names]
                )
            )

            band_descriptions = list(
                itertools.chain.from_iterable(
                    [pt.band_descriptions for pt in data if pt.band_descriptions]
                )
            )

        metadata = dict(
            itertools.chain.from_iterable(
                [pt.metadata.items() for pt in data if pt.metadata]
            )
        )

        return cls(
            arr,
            assets=assets,
            band_names=band_names,
            band_descriptions=band_descriptions,
            dimensions=dimensions,
            coordinates=data[0].coordinates,
            crs=data[0].crs,
            metadata=metadata,
        )

    def apply_expression(self, expression: str) -> "PointData":
        """Apply expression to the image data."""
        if self.is_nd:
            raise ValueError(
                f"`apply_expression` is only supported for 1D (bands) data, got {self.array.ndim}D array with shape {self.array.shape}."
            )

        expression = validate_expression(expression)

        blocks = get_expression_blocks(expression)

        bnames = self.band_names
        if isinstance(self.band_names, dict):
            bnames = self.band_names[self.dimensions[0]]

        bnames = cast(list[str], bnames)

        bdescrs = self.band_descriptions
        if isinstance(self.band_descriptions, dict):
            bdescrs = cast(list[str], self.band_descriptions[self.dimensions[0]])
        bdescrs = cast(list[str], bdescrs)

        data = apply_expression(blocks, bnames, self.array)
        # NOTE: We use dataset mask when mixing bands
        data.mask = numpy.logical_or.reduce(self.array.mask)

        mapexpr = {bnames[idx]: desc for idx, desc in enumerate(bdescrs)}
        _re = re.compile(rf"\b{self.dimensions[0]}[0-9A-Z]+\b")
        band_descriptions = [
            _re.sub(lambda x: mapexpr[x.group()], block) for block in blocks
        ]

        return PointData(
            data,
            assets=self.assets,
            crs=self.crs,
            coordinates=self.coordinates,
            band_descriptions=band_descriptions,
            metadata=self.metadata,
            pixel_location=self.pixel_location,
        )

    def reduce(
        self,
        dim: str,
        func: Callable[..., numpy.ma.MaskedArray],
    ) -> "PointData":
        """Reduce data along a dimension.

        Args:
            dim (str): dimension name to reduce.
            func (callable): reducer function called as `func(array, axis=axis)` (e.g `numpy.ma.mean`).

        Returns:
            PointData: data with `dim` removed (or of length 1 if `dim` was the only dimension).

        """
        if dim not in self.dimensions:
            raise ValueError(
                f"Invalid dimension `{dim}`, should be one of {self.dimensions}."
            )

        axis = self.dimensions.index(dim)
        data = numpy.ma.atleast_1d(numpy.ma.asarray(func(self.array, axis=axis)))

        dims = [d for d in self.dimensions if d != dim] or [dim]
        kwargs: dict[str, Any] = {}
        if (band_names := _reduce_band_metadata(self.band_names, dim, dims)) is not None:
            kwargs["band_names"] = band_names
        if (
            band_descriptions := _reduce_band_metadata(self.band_descriptions, dim, dims)
        ) is not None:
            kwargs["band_descriptions"] = band_descriptions

        metadata = self.metadata or {}
        metadata = {**metadata, "reduced": [*metadata.get("reduced", []), dim]}

        return PointData(
            data,
            dimensions=dims,
            assets=self.assets,
            crs=self.crs,
            coordinates=self.coordinates,
            metadata=metadata,
            nodata=self.nodata,
            pixel_location=self.pixel_location,
            **kwargs,
        )


def masked_and_3d(array: numpy.ndarray) -> numpy.ma.MaskedArray:
    """Makes sure we have a 3D array and mask"""
    if not numpy.ma.isarray(array):
        array = numpy.ma.asarray(array)

    if len(array.shape) < 3:
        array = numpy.expand_dims(array, axis=0)

    array = cast(numpy.ma.MaskedArray, array)

    # when a masked array is totally valid, the mask is set to numpy.ma.nomask
    # https://numpy.org/doc/stable/reference/maskedarray.baseclass.html#numpy.ma.nomask
    # doing `array.mask = False` force the creation of the mask array
    if not array.mask.shape:
        array.mask = False

    return array


def _check_spatial_shape(instance, attribute, value):
    """attrs `on_setattr` hook: a new array must keep the spatial shape (height, width)."""
    if value.shape[-2:] != instance.array.shape[-2:]:
        raise ValueError(
            f"Cannot replace array of spatial shape {instance.array.shape[-2:]} with an array of spatial shape {value.shape[-2:]}, create a new ImageData instead."
        )

    return value


@attr.s
class ImageData:
    """Image Data class.

    Attributes:
        array (numpy.ma.MaskedArray): image values.
        dimensions (list[str]): list of dimension names corresponding to the array.
        band_names (list or dict, optional): name of each band. Defaults to `["b1", "b2", "b3"]` for 3 bands image.
        band_descriptions (list or dict, optional): description of each band. Defaults to `["b1", "b2", "b3"]` for 3 bands image.
        bounds (BoundingBox, optional): bounding box of the data.
        crs (rasterio.crs.CRS, optional): Coordinates Reference System of the bounds.
        transform (Affine, optional): Affine transform for the image.
        assets (list, optional): list of assets used to construct the data values.
        metadata (dict, optional): Additional metadata. Defaults to `{}`.
        nodata (NoData, optional): nodata value for the data.
        dataset_statistics (list, optional): dataset statistics `[(min, max), (min, max)]`
        cutline_mask (numpy.ndarray, optional): Cutline mask for the image.
        alpha_mask (numpy.ndarray, optional): Alpha mask for the image.

    Note: `mask` should be considered as `PER_BAND` so shape should be similar as the data

    Note: `bounds`, `crs` and `transform` are read-only after creation, and `array` can only
    be replaced by an array with the same spatial shape (height, width), so the georeferencing
    always matches the data. Create a new `ImageData` to change them.

    """

    array: numpy.ma.MaskedArray = attr.ib(
        converter=masked_and_3d,
        on_setattr=attr.setters.pipe(attr.setters.convert, _check_spatial_shape),
    )
    dimensions: list[str] = attr.ib(kw_only=True)
    band_names: list[str] | dict[str, list[str]] = attr.ib(kw_only=True)
    band_descriptions: list[str] | dict[str, list[str]] = attr.ib(kw_only=True)
    bounds: BoundingBox | None = attr.ib(
        default=None,
        converter=to_coordsbbox,
        kw_only=True,
        on_setattr=attr.setters.frozen,
    )
    crs: CRS | None = attr.ib(default=None, kw_only=True, on_setattr=attr.setters.frozen)
    transform: Affine | None = attr.ib(
        default=None, kw_only=True, on_setattr=attr.setters.frozen
    )
    assets: list | None = attr.ib(default=None, kw_only=True)
    metadata: dict | None = attr.ib(factory=dict, kw_only=True)
    nodata: NoData | None = attr.ib(default=None, kw_only=True)
    dataset_statistics: Sequence[tuple[float, float]] | None = attr.ib(
        default=None, kw_only=True
    )
    cutline_mask: numpy.ndarray | None = attr.ib(default=None)
    alpha_mask: numpy.ndarray | None = attr.ib(default=None)

    @alpha_mask.validator
    def _check_alpha_mask(self, attribute, value):
        """Make sure alpha mask has valid shape and datatype."""
        if value is not None:
            if (
                len(value.shape) != 2
                or value.shape[0] != self.height
                or value.shape[1] != self.width
            ):
                raise ValueError(
                    f"Invalide shape {value.shape} for AlphaMask, should be of shape {self.height}x{self.width}"
                )

            if not value.dtype == self.array.dtype:
                raise ValueError(
                    f"Invalide dtype {value.dtype} for AlphaMask, should be of {self.array.dtype}"
                )

    @dimensions.default
    def _default_dimensions(self):
        """Return default dimensions based on the array shape.

        By definition, the last two dimensions are assumed to be spatial (y, x).
        """
        if self.is_nd:
            return [f"{ix + 1}d" for ix in range(len(self.array.shape[:-2]))] + ["y", "x"]

        return ["b", "y", "x"]

    @band_names.default
    def _default_band_names(self):
        if self.is_nd:
            return {
                d: [f"{d}{ix + 1}" for ix in list(range(idx))]
                for d, idx in zip(self.dimensions[:-2], self.array.shape[:-2])
            }

        return [f"{self.dimensions[0]}{ix + 1}" for ix in range(self.array.shape[0])]

    @band_descriptions.default
    def _default_band_descriptions(self):
        if self.is_nd:
            return {
                d: [f"{d}{ix + 1}" for ix in list(range(idx))]
                for d, idx in zip(self.dimensions[:-2], self.array.shape[:-2])
            }

        return [f"{self.dimensions[0]}{ix + 1}" for ix in range(self.array.shape[0])]

    def __attrs_post_init__(self):
        """Validate N-D metadata."""
        if self.is_nd:
            assert isinstance(self.band_names, dict), (
                "For Multi-dimensional arrays, band_names should be a dict."
            )
            assert isinstance(self.band_descriptions, dict), (
                "For Multi-dimensional arrays, band_descriptions should be a dict."
            )
            assert len(self.dimensions) == self.array.ndim, (
                "Dimensions should match the array shape."
            )
            assert len(self.band_descriptions) == len(self.array.shape[:-2]), (
                "Band descriptions should match the array shape."
            )
            assert len(self.band_names) == len(self.array.shape[:-2]), (
                "Band names should match the array shape."
            )
        else:
            assert len(self.band_descriptions) == self.array.shape[0], (
                "Band descriptions should match the array shape."
            )
            assert len(self.band_names) == self.array.shape[0], (
                "Band names should match the array shape."
            )
            assert len(self.dimensions) == 3, "Dimensions should match the array shape."

        if self.transform is None:
            # NOTE: `transform` is frozen, we need to bypass attrs `on_setattr`
            object.__setattr__(
                self,
                "transform",
                from_bounds(*self.bounds, self.width, self.height)
                if self.bounds
                else Affine.scale(self.width, -self.height),
            )

    @property
    def is_nd(self) -> bool:
        """Return True if data has more than 3 dimensions (*leading, height, width)."""
        return self.array.ndim > 3

    def _as_3d(self, array: numpy.ndarray) -> numpy.ndarray:
        """Return a flattened version of the data array.

        (*leading, height, width) -> (prod(leading), height, width)

        """
        return array.reshape((-1, *array.shape[-2:]))

    @property
    def data(self) -> numpy.ndarray:
        """Return data part of the masked array."""
        return self.array.data

    @property
    def mask(self) -> numpy.ndarray:
        """Return Mask in form of rasterio dataset mask."""
        # NOTE: if available we return the alpha_mask
        if self.alpha_mask is not None:
            return self.alpha_mask

        minv, maxv = dtype_ranges[str(self.array.dtype)]
        return numpy.where(self._mask, maxv, minv).astype(self.array.dtype)

    @property
    def _mask(self):
        """Return `inverted/merged` mask from data array."""
        return numpy.logical_or.reduce(~self._as_3d(self.array.mask))

    def __iter__(self):
        """Allow for variable expansion (``arr, mask = ImageData``)"""
        for i in (self.array.data, self.mask):
            yield i

    @classmethod
    def from_bytes(cls, data: bytes) -> "ImageData":
        """Create ImageData from bytes.

        Args:
            data (bytes): raster dataset as bytes.

        """
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                category=NotGeoreferencedWarning,
                module="rasterio",
            )
            with MemoryFile(data) as m:
                with m.open() as dataset:
                    indexes = non_alpha_indexes(dataset)
                    if ColorInterp.alpha in dataset.colorinterp:
                        alpha_idx = dataset.colorinterp.index(ColorInterp.alpha) + 1
                        idx = tuple(indexes) + (alpha_idx,)
                        array = dataset.read(indexes=idx)

                        mask = ~array[-1].astype("bool")
                        array = numpy.ma.MaskedArray(array[0:-1])
                        array.mask = mask

                    else:
                        array = dataset.read(indexes=indexes, masked=True)

                    stats = []
                    for ix in indexes:
                        tags = dataset.tags(ix)
                        if all(
                            stat in tags
                            for stat in ["STATISTICS_MINIMUM", "STATISTICS_MAXIMUM"]
                        ):
                            stat_min = float(tags.get("STATISTICS_MINIMUM"))
                            stat_max = float(tags.get("STATISTICS_MAXIMUM"))
                            stats.append((stat_min, stat_max))

                    dataset_statistics = stats if len(stats) == len(indexes) else None

                    return cls(
                        array,
                        crs=dataset.crs,
                        bounds=dataset.bounds,
                        transform=dataset.transform,
                        band_names=[f"b{idx}" for idx in indexes],
                        band_descriptions=[
                            dataset.descriptions[ix - 1] or "" for idx in indexes
                        ],
                        dataset_statistics=dataset_statistics,
                        nodata=dataset.nodata,
                        metadata=dataset.tags(),
                    )

    @classmethod
    def create_from_list(
        cls,
        data: Sequence["ImageData"],
        stack_on_dim: str | None = None,
    ) -> "ImageData":
        """Create ImageData from a sequence of ImageData objects.

        Args:
            data (sequence): sequence of ImageData.
            stack_on_dim (str, optional): Stack the data along a new leading dimension with this name, instead of concatenating them along the first dimension.

        """
        if len(data) == 1 and not stack_on_dim:
            return data[0]

        if stack_on_dim:
            if stack_on_dim in data[0].dimensions:
                raise ValueError(
                    f"Dimension '{stack_on_dim}' already exists in {data[0].dimensions}."
                )

            if any(
                img.dimensions != data[0].dimensions
                or img.array.shape[:-2] != data[0].array.shape[:-2]
                for img in data
            ):
                raise ValueError(
                    "Cannot stack ImageData with different dimensions or non-spatial shapes."
                )

        elif any(img.is_nd for img in data):
            raise ValueError(
                "Cannot concatenate N-D ImageData, only 3D (bands, height, width) data is supported."
            )

        h, w = zip(*[(img.height, img.width) for img in data])

        # Get cutline mask and transform at highest resolution.
        max_h, max_w = max(h), max(w)
        ref_img = next(img for img in data if img.height == max_h and img.width == max_w)
        cutline_mask = ref_img.cutline_mask
        transform = ref_img.transform

        # NOTE: input ImageData are not modified, resized arrays are only used for the output
        arrays = [img.array for img in data]
        if len(set(h)) > 1 or len(set(w)) > 1:
            warnings.warn(
                "Cannot concatenate images with different sizes. Will resize using max width/height.",
                UserWarning,
            )
            for ix, img in enumerate(data):
                if img.height == max_h and img.width == max_w:
                    continue
                # N-D data are flattened to 3D for resizing
                out_shape = (*img.array.shape[:-2], max_h, max_w)
                arrays[ix] = numpy.ma.MaskedArray(
                    resize_array(img._as_3d(img.array.data), max_h, max_w).reshape(  # type: ignore [arg-type]
                        out_shape
                    ),
                    mask=resize_array(
                        img._as_3d(img.array.mask).astype("uint8"),  # type: ignore [arg-type]
                        max_h,
                        max_w,
                    )
                    .astype("bool")
                    .reshape(out_shape),
                )

        assets = list(
            dict.fromkeys(
                itertools.chain.from_iterable([img.assets for img in data if img.assets])
            )
        )

        bounds_values = [img.bounds for img in data if img.bounds]
        bounds = bounds_values[0] if bounds_values else None

        crs_values = [img.crs for img in data if img.crs]
        crs = crs_values[0] if crs_values else None

        band_names: list[str] | dict[str, list[str]]
        band_descriptions: list[str] | dict[str, list[str]]

        # 2D data (single `b` band) are stacked directly on the new dimension
        if stack_on_dim and all(
            img.dimensions[0] == "b" and img.array.shape[:-2] == (1,) for img in data
        ):
            arr = numpy.ma.concatenate(arrays)
            dimensions = [stack_on_dim, *data[0].dimensions[1:]]
            band_names = [f"{stack_on_dim}{ix + 1}" for ix in range(len(data))]
            band_descriptions = band_names.copy()
            dataset_statistics = None

        # 3D data (or higher) are stacked along the new dimension
        elif stack_on_dim:
            arr = numpy.ma.stack(arrays)
            dimensions = [stack_on_dim, *data[0].dimensions]

            # 3D data have list band_names/band_descriptions for the first dimension
            labels = [f"{stack_on_dim}{ix + 1}" for ix in range(len(data))]
            band_names = {
                stack_on_dim: labels,
                **(
                    data[0].band_names
                    if isinstance(data[0].band_names, dict)
                    else {data[0].dimensions[0]: data[0].band_names}
                ),
            }
            band_descriptions = {
                stack_on_dim: labels,
                **(
                    data[0].band_descriptions
                    if isinstance(data[0].band_descriptions, dict)
                    else {data[0].dimensions[0]: data[0].band_descriptions}
                ),
            }
            dataset_statistics = None

        # If no stacking dimension is provided, concatenate along the existing dimensions
        else:
            arr = numpy.ma.concatenate(arrays)
            dimensions = data[0].dimensions

            band_names = list(
                itertools.chain.from_iterable(
                    [img.band_names for img in data if img.band_names]
                )
            )

            band_descriptions = list(
                itertools.chain.from_iterable(
                    [img.band_descriptions for img in data if img.band_descriptions]
                )
            )

            stats = list(
                itertools.chain.from_iterable(
                    [img.dataset_statistics for img in data if img.dataset_statistics]
                )
            )
            dataset_statistics = stats if len(stats) == len(band_names) else None

        metadata = dict(
            itertools.chain.from_iterable(
                [img.metadata.items() for img in data if img.metadata]
            )
        )

        return cls(
            arr,
            dimensions=dimensions,
            band_names=band_names,
            band_descriptions=band_descriptions,
            assets=assets,
            crs=crs,
            bounds=bounds,
            transform=transform,
            metadata=metadata,
            dataset_statistics=dataset_statistics,
            cutline_mask=cutline_mask,
        )

    def data_as_image(self) -> numpy.ndarray:
        """Return the data array reshaped into an image processing/visualization software friendly order.

        (bands, rows, columns) -> (rows, columns, bands).

        """
        if self.is_nd:
            raise ValueError(
                f"`data_as_image` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        return reshape_as_image(self.array)

    @property
    def width(self) -> int:
        """Width of the data array."""
        return self.array.shape[-1]

    @property
    def height(self) -> int:
        """Height of the data array."""
        return self.array.shape[-2]

    def rescale(
        self,
        in_range: Sequence[IntervalTuple],
        out_range: Sequence[IntervalTuple] = ((0, 255),),
        out_dtype: str | numpy.number = "uint8",
    ) -> Self:
        """Rescale data in place."""
        if self.is_nd:
            raise ValueError(
                f"`rescale` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        self.array = rescale_image(
            self.array,
            in_range=in_range,
            out_range=out_range,
            out_dtype=out_dtype,
        )
        if self.alpha_mask is not None:
            self.alpha_mask = linear_rescale(
                self.alpha_mask,
                in_range=dtype_ranges[str(self.alpha_mask.dtype)],
                out_range=dtype_ranges[out_dtype],
            ).astype(out_dtype)

        return self

    def apply_color_formula(self, color_formula: str | None) -> Self:
        """Apply color-operations formula in place."""
        if self.is_nd:
            raise ValueError(
                f"`apply_color_formula` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        out = self.array.data
        out[out < 0] = 0

        for ops in parse_operations(color_formula):
            out = scale_dtype(ops(to_math_type(out)), numpy.uint8)

        data = numpy.ma.MaskedArray(out)
        data.mask = self.array.mask
        self.array = data

        # NOTE: we need to rescale the alpha mask if not in Uint8
        if self.alpha_mask is not None and self.alpha_mask.dtype != "uint8":
            self.alpha_mask = linear_rescale(
                self.alpha_mask, in_range=dtype_ranges[str(self.alpha_mask.dtype)]
            ).astype("uint8")

        return self

    def apply_colormap(self, colormap: ColorMapType) -> "ImageData":
        """Apply colormap to the image data."""
        if self.is_nd:
            raise ValueError(
                f"`apply_colormap` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        data, alpha = apply_cmap(self.array.data, colormap)

        array = numpy.ma.MaskedArray(data)

        # `inValid/Valid` values for colormaped datatype (e.g 0 for uint8)
        invalid, valid = dtype_ranges[str(alpha.dtype)]

        # Combine both dataset mask and alpha from colormap
        array.mask = numpy.bitwise_or(alpha != valid, ~self._mask)

        if self.alpha_mask is not None:
            warnings.warn(
                "Alpha Mask value ignored from the input ImageData object when applying colormap.",
                UserWarning,
            )

        return ImageData(
            array,
            assets=self.assets,
            crs=self.crs,
            bounds=self.bounds,
            transform=self.transform,
            metadata=self.metadata,
            # NOTE: make sure masked part from initial data are also masked in alpha band
            alpha_mask=numpy.where(~self._mask, invalid, alpha),
        )

    def apply_expression(self, expression: str) -> "ImageData":
        """Apply expression to the image data."""
        if self.is_nd:
            raise ValueError(
                f"`apply_expression` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        expression = validate_expression(expression)

        blocks = get_expression_blocks(expression)

        bnames = self.band_names
        if isinstance(self.band_names, dict):
            bnames = self.band_names[self.dimensions[0]]
        bnames = cast(list[str], bnames)

        bdescrs = self.band_descriptions
        if isinstance(self.band_descriptions, dict):
            bdescrs = cast(list[str], self.band_descriptions[self.dimensions[0]])
        bdescrs = cast(list[str], bdescrs)

        stats = self.dataset_statistics
        if stats and len(stats) == self.array.shape[0]:
            res = []
            for prod in itertools.product(*stats):  # type: ignore
                res.append(apply_expression(blocks, bnames, numpy.array(prod)))

            stats = list(
                zip(
                    [float(min(r)) for r in zip(*res)],
                    [float(max(r)) for r in zip(*res)],
                )
            )

        data = apply_expression(blocks, bnames, self.array.copy())
        # NOTE: We use dataset mask when mixing bands
        data.mask = numpy.logical_or.reduce(self.array.mask)

        mapexpr = {bnames[idx]: desc for idx, desc in enumerate(bdescrs)}
        _re = re.compile(rf"\b{self.dimensions[0]}[0-9A-Z]+\b")
        band_descriptions = [
            _re.sub(lambda x: mapexpr[x.group()], block) for block in blocks
        ]

        return ImageData(
            data,
            assets=self.assets,
            crs=self.crs,
            bounds=self.bounds,
            transform=self.transform,
            band_descriptions=band_descriptions,
            metadata=self.metadata,
            dataset_statistics=stats,
            alpha_mask=self.alpha_mask.astype(data.dtype)
            if self.alpha_mask is not None
            else None,
        )

    def reduce(
        self,
        dim: str,
        func: Callable[..., numpy.ma.MaskedArray],
    ) -> "ImageData":
        """Reduce data along a non-spatial dimension.

        Args:
            dim (str): non-spatial dimension name to reduce.
            func (callable): reducer function called as `func(array, axis=axis)` (e.g `numpy.ma.mean`).

        Returns:
            ImageData: data with `dim` removed (or of length 1 if `dim` was the only non-spatial dimension).

        """
        if dim not in self.dimensions[:-2]:
            raise ValueError(
                f"Invalid dimension `{dim}`, should be one of {self.dimensions[:-2]}."
            )

        axis = self.dimensions.index(dim)
        data = numpy.ma.asarray(func(self.array, axis=axis))

        dims = [d for d in self.dimensions[:-2] if d != dim] or [dim]
        kwargs: dict[str, Any] = {}
        if (band_names := _reduce_band_metadata(self.band_names, dim, dims)) is not None:
            kwargs["band_names"] = band_names
        if (
            band_descriptions := _reduce_band_metadata(self.band_descriptions, dim, dims)
        ) is not None:
            kwargs["band_descriptions"] = band_descriptions

        metadata = self.metadata or {}
        metadata = {**metadata, "reduced": [*metadata.get("reduced", []), dim]}

        return ImageData(
            data,
            dimensions=[*dims, *self.dimensions[-2:]],
            assets=self.assets,
            crs=self.crs,
            bounds=self.bounds,
            transform=self.transform,
            metadata=metadata,
            nodata=self.nodata,
            cutline_mask=self.cutline_mask,
            alpha_mask=self.alpha_mask,
            **kwargs,
        )

    def resize(
        self,
        height: int,
        width: int,
        resampling_method: RIOResampling = "nearest",
    ) -> "ImageData":
        """Resize data and mask."""
        leading = self.array.shape[:-2]
        shape = (*leading, height, width)
        if numpy.prod(shape) * self.array.dtype.itemsize > MAX_ARRAY_SIZE:
            raise MaxArraySizeError(
                f"Maximum array limit {MAX_ARRAY_SIZE} reached, trying to put Array of {shape} in memory."
            )

        data = resize_array(
            self._as_3d(self.array.data), height, width, resampling_method
        ).reshape((*leading, height, width))
        mask = (
            resize_array(
                self._as_3d(numpy.ma.getmaskarray(self.array).astype("uint8")),
                height,
                width,
                resampling_method,
            )
            .astype("bool")
            .reshape((*leading, height, width))
        )
        alpha_mask = self.alpha_mask
        if alpha_mask is not None:
            alpha_mask = resize_array(alpha_mask.copy(), height, width, resampling_method)

        return ImageData(
            numpy.ma.MaskedArray(data, mask=mask),
            assets=self.assets,
            crs=self.crs,
            bounds=self.bounds,
            transform=self.transform
            @ Affine.scale(self.width / width, self.height / height),
            band_names=self.band_names,
            band_descriptions=self.band_descriptions,
            dimensions=self.dimensions,
            nodata=self.nodata,
            metadata=self.metadata,
            dataset_statistics=self.dataset_statistics,
            alpha_mask=alpha_mask,
        )

    def clip(self, bbox: BBox) -> "ImageData":
        """Clip data and mask to a bbox."""
        row_slice, col_slice = window_from_bounds(
            *bbox, transform=self.transform
        ).toslices()

        alpha_mask: numpy.ndarray | None = None
        if self.alpha_mask is not None:
            alpha_mask = self.alpha_mask[row_slice, col_slice].copy()

        return ImageData(
            self.array[..., row_slice, col_slice].copy(),
            assets=self.assets,
            crs=self.crs,
            bounds=bbox,
            transform=self.transform
            @ Affine.translation(col_slice.start, row_slice.start),
            band_names=self.band_names,
            band_descriptions=self.band_descriptions,
            dimensions=self.dimensions,
            nodata=self.nodata,
            metadata=self.metadata,
            dataset_statistics=self.dataset_statistics,
            alpha_mask=alpha_mask,
        )

    def post_process(
        self,
        in_range: Sequence[IntervalTuple] | None = None,
        out_dtype: str | numpy.number = "uint8",
        color_formula: str | None = None,
        **kwargs: Any,
    ) -> "ImageData":
        """Post-process image data.

        Args:
            in_range (tuple): input min/max bounds value to rescale from.
            out_dtype (str, optional): output datatype after rescaling. Defaults to `uint8`.
            color_formula (str, optional): color-ops formula (see: https://github.com/vincentsarago/color-ops).
            kwargs (optional): keyword arguments to forward to `rio_tiler.utils.linear_rescale`.

        Returns:
            ImageData: new ImageData object with the updated data.

        Examples:
            >>> img.post_process(in_range=((0, 16000), ))

            >>> img.post_process(color_formula="Gamma RGB 4.1")

        """
        img = ImageData(
            self.array.copy(),
            crs=self.crs,
            bounds=self.bounds,
            transform=self.transform,
            assets=self.assets,
            metadata=self.metadata,
            dataset_statistics=self.dataset_statistics,
            alpha_mask=self.alpha_mask.copy() if self.alpha_mask is not None else None,
        )

        if in_range:
            img.rescale(in_range, out_dtype=out_dtype, **kwargs)

        if color_formula:
            img.apply_color_formula(color_formula)

        return img

    def render(
        self,
        add_mask: bool = True,
        img_format: str = "PNG",
        colormap: ColorMapType | None = None,
        **kwargs,
    ) -> bytes:
        """Render data to image blob.

        Args:
            add_mask (bool, optional): add mask to output image. Defaults to `True`.
            img_format (str, optional): output image format. Defaults to `PNG`.
            colormap (dict or sequence, optional): RGBA Color Table dictionary or sequence.
            kwargs (optional): keyword arguments to forward to `rio_tiler.utils.render`.

        Returns:
            bytes: image.

        """
        img_format = img_format.upper()

        if self.is_nd:
            if img_format not in ("NPY", "NPZ"):
                raise ValueError(
                    f"Cannot render {self.array.ndim}D array to `{img_format}`, only `NPY` and `NPZ` formats are supported for N-D data."
                )

            if img_format == "NPY" and add_mask:
                raise ValueError(
                    "Cannot add mask to N-D array with `NPY` format, use `NPZ` or `add_mask=False`."
                )

        if img_format == "GTIFF":
            if "transform" not in kwargs:
                kwargs.update({"transform": self.transform})
            if "crs" not in kwargs and self.crs:
                kwargs.update({"crs": self.crs})

        array = self.array
        mask = self.mask if add_mask else None

        datatype_range = self.dataset_statistics or (dtype_ranges[str(array.dtype)],)

        if not colormap:
            format_dtypes = {
                "PNG": ["uint8", "uint16"],
                "JPEG": ["uint8"],
                "WEBP": ["uint8"],
                "JP2OPENJPEG": ["uint8", "int16", "uint16"],
            }
            valid_dtypes = format_dtypes.get(img_format, [])
            if valid_dtypes and array.dtype not in valid_dtypes:
                warnings.warn(
                    f"Invalid type: `{array.dtype}` for the `{img_format}` driver. Data will be rescaled using min/max type bounds or dataset_statistics.",
                    InvalidDatatypeWarning,
                )
                # rescale_image mutates and may change dtype — copy first
                array = rescale_image(array.copy(), in_range=datatype_range)
                if mask is not None:
                    mask = linear_rescale(mask, in_range=dtype_ranges[str(array.dtype)])

        if add_mask:
            return render(
                array.data,
                mask,
                img_format=img_format,
                colormap=colormap,
                **kwargs,
            )

        return render(array.data, img_format=img_format, colormap=colormap, **kwargs)

    def to_raster(self, dst_path: str, *, driver: str = "GTIFF", **kwargs: Any) -> None:
        """Save ImageData array to file."""
        if self.is_nd:
            raise ValueError(
                f"`to_raster` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        if driver.upper() == "GTIFF":
            if "transform" not in kwargs:
                kwargs.update({"transform": self.transform})
            if "crs" not in kwargs and self.crs:
                kwargs.update({"crs": self.crs})

        write_nodata = self.nodata is not None
        count, height, width = self.array.shape

        output_profile = {
            "dtype": self.array.dtype,
            "count": count if write_nodata else count + 1,
            "height": height,
            "width": width,
            "nodata": self.nodata,
        }
        output_profile.update(kwargs)

        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                category=NotGeoreferencedWarning,
                module="rasterio",
            )
            with rasterio.open(dst_path, "w", driver=driver, **output_profile) as dst:
                dst.write(self.data, indexes=list(range(1, count + 1)))

                # Use Mask as an alpha band
                if not write_nodata:
                    if ColorInterp.alpha not in dst.colorinterp:
                        dst.colorinterp = *dst.colorinterp[:-1], ColorInterp.alpha
                    dst.write(self.mask.astype(self.array.dtype), indexes=count + 1)

        return

    def statistics(
        self,
        categorical: bool = False,
        categories: list[float] | None = None,
        percentiles: list[int] | None = None,
        hist_options: dict | None = None,
        coverage: numpy.ndarray | None = None,
    ) -> dict[str, BandStatistics]:
        """Return statistics from ImageData."""
        if self.is_nd:
            raise ValueError(
                f"`statistics` only supports 3D (bands, height, width) data, got array with shape {self.array.shape}."
            )

        hist_options = hist_options or {}

        stats = get_array_statistics(
            self.array,
            categorical=categorical,
            categories=categories,
            percentiles=percentiles,
            coverage=coverage,
            **hist_options,
        )

        # NOTE: statistics are only supported for 3D data so band_descriptions/band_names is a list
        band_descriptions = (
            self.band_descriptions[self.dimensions[0]]
            if isinstance(self.band_descriptions, dict)
            else self.band_descriptions
        )
        band_names = (
            self.band_names[self.dimensions[0]]
            if isinstance(self.band_names, dict)
            else self.band_names
        )
        return {
            f"{band_names[ix]}": BandStatistics(
                **stats[ix],
                description=band_descriptions[ix],
            )
            for ix in range(len(stats))
        }

    def get_coverage_array(
        self,
        shape: dict,
        shape_crs: CRS = WGS84_CRS,
        cover_scale: int = 10,
    ) -> NDArray[numpy.floating]:
        """Get Coverage array for a Geometry.

        Args:
            shape (Dict): GeoJSON geometry or Feature.
            shape_crs (rasterio.crs.CRS): Coordinates Reference System of shape.
            cover_scale (int, optional):
                Scale used when generating coverage estimates of each
                raster cell by vector feature. Coverage is generated by
                rasterizing the feature at a finer resolution than the raster then using a summation to aggregate
                to the raster resolution and dividing by the square of cover_scale
                to get coverage value for each cell. Increasing cover_scale
                will increase the accuracy of coverage values; three orders
                magnitude finer resolution (cover_scale=1000) is usually enough to
                get coverage estimates with <1% error in individual edge cells coverage
                estimates, though much smaller values (e.g., cover_scale=10) are often
                sufficient (<10% error) and require less memory.

        Returns:
            numpy.array: percent coverage.

        Note: code adapted from https://github.com/perrygeo/python-rasterstats/pull/136 by @sgoodm

        """
        shape = _validate_shape_input(shape)

        if self.crs != shape_crs:
            shape = transform_geom(shape_crs, self.crs, shape)

        cover_array = rasterize(
            [(shape, 1)],
            out_shape=(self.height * cover_scale, self.width * cover_scale),
            transform=self.transform @ Affine.scale(1 / cover_scale),
            all_touched=True,
            fill=0,
            dtype="uint8",
        )
        cover_array = cover_array.reshape(
            (self.height, cover_scale, self.width, cover_scale)
        )

        return cover_array.sum(axis=(1, 3), dtype="float32") / (cover_scale**2)

    def reproject(
        self,
        dst_crs: CRS,
        resolution: tuple[float, float] | None = None,
        reproject_method: WarpResampling = "nearest",
    ) -> "ImageData":
        """Reproject data and mask."""
        dst_transform, w, h = calculate_default_transform(
            self.crs,
            dst_crs,
            self.width,
            self.height,
            *self.bounds,
            resolution=resolution,
        )

        leading = self.array.shape[:-2]
        # NOTE: Destination must start fully masked: GDAL skips the chunks
        # with no source pixels, leaving the initial mask untouched.
        destination = numpy.ma.masked_array(
            numpy.zeros((int(numpy.prod(leading)), h, w), self.array.dtype),
            mask=True,
        )

        destination, _ = reproject(
            self._as_3d(self.array),
            destination,
            src_transform=self.transform,
            src_crs=self.crs,
            dst_transform=dst_transform,
            dst_crs=dst_crs,
            resampling=Resampling[reproject_method],
        )

        alpha_mask = self.alpha_mask
        if self.alpha_mask is not None:
            alpha_mask = numpy.zeros((h, w), dtype=self.alpha_mask.dtype)
            alpha_mask, _ = reproject(
                self.alpha_mask,
                alpha_mask,
                src_transform=self.transform,
                src_crs=self.crs,
                dst_transform=dst_transform,
                dst_crs=dst_crs,
                resampling=Resampling[reproject_method],
            )

        bounds = array_bounds(h, w, dst_transform)

        return ImageData(
            destination.reshape((*leading, h, w)),
            assets=self.assets,
            crs=dst_crs,
            bounds=bounds,
            band_names=self.band_names,
            band_descriptions=self.band_descriptions,
            dimensions=self.dimensions,
            nodata=self.nodata,
            metadata=self.metadata,
            dataset_statistics=self.dataset_statistics,
            alpha_mask=alpha_mask,
        )
