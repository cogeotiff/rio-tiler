"""rio_tiler.utils: utility functions."""

import asyncio
import math
import time
import warnings
from collections.abc import Callable, Generator
from functools import wraps
from io import BytesIO
from threading import Lock
from typing import Any, ParamSpec, Sequence, TypeVar, cast

import numpy
import rasterio
import rasterio.env
from affine import Affine
from cachetools import LRUCache, cached
from numpy.typing import NDArray
from rasterio import windows
from rasterio.crs import CRS
from rasterio.dtypes import _gdal_typename, dtype_ranges
from rasterio.enums import ColorInterp, MaskFlags, Resampling
from rasterio.errors import NotGeoreferencedWarning, WindowError
from rasterio.features import is_valid_geom
from rasterio.io import DatasetReader, DatasetWriter, MemoryFile
from rasterio.rio.helpers import coords
from rasterio.transform import from_bounds, rowcol
from rasterio.vrt import WarpedVRT
from rasterio.warp import calculate_default_transform, transform_bounds, transform_geom

from rio_tiler.colormap import apply_cmap
from rio_tiler.constants import WEB_MERCATOR_CRS, WGS84_CRS
from rio_tiler.errors import InvalidFormat, RioTilerError
from rio_tiler.types import BBox, ColorMapType, IntervalTuple, RIOResampling

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _chunks(my_list: Sequence, chuck_size: int) -> Generator[Sequence, None, None]:
    """Yield successive n-sized chunks from l."""
    for i in range(0, len(my_list), chuck_size):
        yield my_list[i : i + chuck_size]


def _get_width_height(max_size, dataset_height, dataset_width) -> tuple[int, int]:
    """Get Output Width/Height based on a max_size and dataset shape."""
    if max(dataset_height, dataset_width) < max_size:
        return dataset_height, dataset_width

    ratio = dataset_height / dataset_width
    if ratio > 1:
        height = max_size
        width = math.ceil(height / ratio)
    else:
        width = max_size
        height = math.ceil(width * ratio)

    return height, width


def has_width_or_height(
    w: int | None = None,
    h: int | None = None,
):
    """Check if one and only one size (width, height) is valid."""
    iterator = iter([w, h])
    return any(iterator) and not any(iterator)


# TODO: deprecate _missing_size in favor of has_width_or_height
# remove in 10.0
_missing_size = has_width_or_height


# Ref: https://stackoverflow.com/posts/73905572
def _weighted_quantiles(
    values: NDArray[numpy.floating],
    weights: NDArray[numpy.floating],
    quantiles: Sequence[float] = (0.5,),
) -> list[float]:
    i = numpy.argsort(values)
    # accumulate in float64 so large float32 weights (e.g coverage arrays)
    # do not lose precision once the cumulative sum exceeds 2**24
    c = numpy.cumsum(weights[i], dtype="float64")
    q = numpy.atleast_1d(quantiles) * c[-1]
    return [float(value) for value in values[i[numpy.searchsorted(c, q)]]]


# Ref: https://stackoverflow.com/questions/2413522
def _weighted_stdev(
    values: NDArray[numpy.floating],
    weights: NDArray[numpy.floating],
) -> float:
    average = numpy.ma.average(values, weights=weights)
    variance = numpy.ma.average((values - average) ** 2, weights=weights)
    return float(math.sqrt(variance))


def get_array_statistics(
    data: numpy.ma.MaskedArray,
    categorical: bool = False,
    categories: list[float] | None = None,
    percentiles: list[int] | None = None,
    coverage: NDArray[numpy.floating] | None = None,
    **kwargs: Any,
) -> list[dict[Any, Any]]:
    """Calculate per band array statistics.

    Args:
        data (numpy.ma.MaskedArray): input masked array data to get the statistics from.
        categorical (bool): treat input data as categorical data. Defaults to `False`.
        categories (list of numbers, optional): list of categories to return value for.
        percentiles (list of numbers, optional): list of percentile values to calculate. Defaults to `[2, 98]`.
        coverage (numpy.array, optional): Data coverage fraction.
        kwargs (optional): options to forward to `numpy.histogram` function (only applies for non-categorical data).

    Returns:
        list: list of array statistics (dict)

    Examples:
        >>> data = numpy.ma.zeros((1, 256, 256))
        >>> get_array_statistics(data)
        [
            {
                'min': 0.0,
                'max': 0.0,
                'mean': 0.0,
                'count': 65536.0,
                'sum': 0.0,
                'std': 0.0,
                'median': 0.0,
                'majority': 0.0,
                'minority': 0.0,
                'unique': 1.0,
                'percentile_2': 0.0,
                'percentile_98': 0.0,
                'histogram': [
                    [0, 0, 0, 0, 0, 65536, 0, 0, 0, 0],
                    [-0.5, -0.4, -0.3, -0.19999999999999996, -0.09999999999999998, 0.0, 0.10000000000000009, 0.20000000000000007, 0.30000000000000004, 0.4, 0.5]
                ],
                'valid_pixels': 65536.0,
                'masked_pixels': 0.0,
                'valid_percent': 100.0
            }
        ]

    """
    percentiles = percentiles or [2, 98]

    if len(data.shape) < 3:
        data = numpy.ma.expand_dims(data, axis=0)  # type: ignore [assignment]

    output: list[dict[Any, Any]] = []
    percentiles_names = [f"percentile_{int(p)}" for p in percentiles]

    if coverage is not None:
        assert coverage.shape == (
            data.shape[1],
            data.shape[2],
        ), (
            f"Invalid shape ({coverage.shape}) for Coverage, expected {(data.shape[1], data.shape[2])}"
        )

    else:
        coverage = numpy.ones((data.shape[1], data.shape[2]))

    coverage_pixels = numpy.count_nonzero(coverage)

    # Avoid non masked nan/inf values
    numpy.ma.fix_invalid(data, copy=False)

    for b in range(data.shape[0]):
        data_comp = data[b].compressed()

        keys, counts = numpy.unique(data_comp, return_counts=True)

        valid_pixels = float(data_comp.size)
        masked_pixels = float(data[b].size - data_comp.size)
        valid_percent = round(min(valid_pixels / coverage_pixels, 1) * 100, 2)

        if categorical:
            h_keys = numpy.array(categories).astype(keys.dtype) if categories else keys
            # keys is sorted (from numpy.unique); map each requested category to its count
            if counts.size:
                pos = numpy.minimum(numpy.searchsorted(keys, h_keys), counts.size - 1)
                h_counts = numpy.where(keys[pos] == h_keys, counts[pos], 0)
            else:
                h_counts = numpy.zeros(h_keys.shape, dtype=counts.dtype)
            histogram = [h_counts.tolist(), h_keys.tolist()]
        else:
            h_counts, h_keys = numpy.histogram(data_comp, **kwargs)
            histogram = [h_counts.tolist(), h_keys.tolist()]

        # Data coverage fractions
        data_cov = data[b] * coverage
        # Coverage Array + data mask
        masked_coverage = numpy.ma.MaskedArray(coverage, mask=data_cov.mask)

        if valid_pixels:
            coverage_comp = masked_coverage.compressed()
            # TODO: when switching to numpy~=2.0
            # percentiles_values = numpy.percentile(
            #     data_comp, percentiles, weights=coverage.flatten()
            # ).tolist()
            # Sort once for all weighted-quantile calculations (percentiles + median)
            quantiles_values = _weighted_quantiles(
                data_comp,
                coverage_comp,
                [pp / 100.0 for pp in percentiles] + [0.5],
            )
            percentiles_values = quantiles_values[:-1]
            med = quantiles_values[-1]
            majority = float(keys[counts.argmax()])
            minority = float(keys[counts.argmin()])
            std = _weighted_stdev(data_comp, coverage_comp)
            _min = float(data[b].min())
            _max = float(data[b].max())
            _mean = float(data_cov.sum() / masked_coverage.sum())
            _count = float(masked_coverage.sum())
            _sum = float(data_cov.sum())

        else:
            percentiles_values = [numpy.nan] * len(percentiles_names)
            majority = numpy.nan
            minority = numpy.nan
            std = numpy.nan
            med = numpy.nan
            _min = numpy.nan
            _max = numpy.nan
            _count = 0
            _sum = 0
            _mean = numpy.nan

        output.append(
            {
                # Minimum value, not taking coverage fractions into account.
                "min": _min,
                # Maximum value, not taking coverage fractions into account.
                "max": _max,
                # Mean value, weighted by the percent of each cell that is covered.
                "mean": _mean,
                # Sum of all non-masked cell coverage fractions.
                "count": _count,
                # Sum of values, weighted by their coverage fractions.
                "sum": _sum,
                # Population standard deviation of cell values, taking into account coverage fraction.
                "std": std,
                # Median value of cells, weighted by the percent of each cell that is covered.
                "median": med,
                # The value occupying the greatest number of cells.
                "majority": majority,
                # The value occupying the least number of cells.
                "minority": minority,
                # Unique values.
                "unique": float(counts.size),
                # quantiles
                **dict(zip(percentiles_names, percentiles_values)),
                "histogram": histogram,
                # Number of non-masked cells, not taking coverage fractions into account.
                "valid_pixels": valid_pixels,
                # Number of masked cells, not taking coverage fractions into account.
                "masked_pixels": masked_pixels,
                # Percent of valid cells
                "valid_percent": valid_percent,
            }
        )

    return output


# https://github.com/OSGeo/gdal/blob/b1c9c12ad373e40b955162b45d704070d4ebf7b0/gdal/frmts/ingr/IngrTypes.cpp#L191
def _div_round_up(a: int, b: int) -> int:
    return (a // b) if (a % b) == 0 else (a // b) + 1


def _round_window(window: windows.Window) -> windows.Window:
    (row_start, row_stop), (col_start, col_stop) = window.toranges()
    row_start, row_stop = int(math.floor(row_start)), int(math.ceil(row_stop))
    col_start, col_stop = int(math.floor(col_start)), int(math.ceil(col_stop))
    return windows.Window(
        col_off=col_start,
        row_off=row_start,
        width=max(col_stop - col_start, 0.0),
        height=max(row_stop - row_start, 0.0),
    )


def get_overview_level(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    bounds: BBox,
    height: int,
    width: int,
    dst_crs: CRS = WEB_MERCATOR_CRS,
) -> int:
    """Return the overview level corresponding to the tile resolution.

    Freely adapted from https://github.com/OSGeo/gdal/blob/41993f127e6e1669fbd9e944744b7c9b2bd6c400/gdal/apps/gdalwarp_lib.cpp#L2293-L2362

    Args:
        src_dst (rasterio.io.DatasetReader or rasterio.io.DatasetWriter or rasterio.vrt.WarpedVRT): Rasterio dataset.
        bounds (tuple): Bounding box coordinates in target crs (**dst_crs**).
        height (int): Desired output height of the array for the input bounds.
        width (int): Desired output width of the array for the input bounds.
        dst_crs (rasterio.crs.CRS, optional): Target Coordinate Reference System. Defaults to `epsg:3857`.

    Returns:
        int: Overview level.

    """
    dst_transform, _, _ = calculate_default_transform(
        src_dst.crs, dst_crs, src_dst.width, src_dst.height, *src_dst.bounds
    )
    src_res = dst_transform.a

    # Compute what the "natural" output resolution
    # (in pixels) would be for this input dataset
    vrt_transform = from_bounds(*bounds, width, height)
    target_res = vrt_transform.a

    ovr_idx = -1
    if target_res > src_res:
        res = [src_res * decim for decim in src_dst.overviews(1)]

        for idx in range(ovr_idx, len(res) - 1):
            ovr_idx = idx
            ovrRes = src_res if ovr_idx < 0 else res[ovr_idx]
            nextRes = res[ovr_idx + 1]

            if (ovrRes < target_res) and (nextRes > target_res):
                break

            if abs(ovrRes - target_res) < 1e-1:
                break

        else:
            ovr_idx = len(res) - 1

    return ovr_idx


def get_vrt_transform(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    bounds: BBox,
    height: int | None = None,
    width: int | None = None,
    dst_crs: CRS = WEB_MERCATOR_CRS,
    window_precision: int = 6,
    align_bounds_with_dataset: bool = False,
) -> tuple[Affine, int, int]:
    """Calculate VRT transform.

    Args:
        src_dst (rasterio.io.DatasetReader or rasterio.io.DatasetWriter or rasterio.vrt.WarpedVRT): Rasterio dataset.
        bounds (tuple): Bounding box coordinates in target crs (**dst_crs**).
        height (int, optional): Output height of the array for the input bounds.
        width (int, optional): Output width of the array for the input bounds.
        dst_crs (rasterio.crs.CRS, optional): Target Coordinate Reference System. Defaults to `epsg:3857`.
        align_bounds_with_dataset (bool): Align input bounds with dataset transform. Defaults to `False`.

    Returns:
        tuple: VRT transform (affine.Affine), width (int) and height (int)

    """
    # 1. Get the Dataset Resolution in the output crs
    if src_dst.crs != dst_crs:
        src_width = src_dst.width
        src_height = src_dst.height
        src_bounds = list(src_dst.bounds)

        # Fix for https://github.com/cogeotiff/rio-tiler/issues/654
        #
        # When using `calculate_default_transform` with dataset
        # which span at high/low latitude outside the area_of_use
        # of the WebMercator projection, we `crop` the dataset
        # to get the transform (resolution).
        #
        # Note: Should be handled in gdal 3.8 directly
        # https://github.com/OSGeo/gdal/pull/8775
        if (
            src_dst.crs == WGS84_CRS
            and dst_crs == WEB_MERCATOR_CRS
            and (src_bounds[1] < -85.06 or src_bounds[3] > 85.06)
        ):
            warnings.warn(
                "Adjusting dataset latitudes to avoid re-projection overflow",
                UserWarning,
            )
            src_bounds[1] = max(src_bounds[1], -85.06)
            src_bounds[3] = min(src_bounds[3], 85.06)
            w = windows.from_bounds(*src_bounds, transform=src_dst.transform)
            src_height = round(w.height)
            src_width = round(w.width)

        # Specific FIX when bounds and transform are inverted
        # See: https://github.com/US-GHG-Center/veda-config-ghg/pull/333
        elif (
            src_dst.crs == WGS84_CRS
            and dst_crs == WEB_MERCATOR_CRS
            and (src_bounds[1] > 85.06 or src_bounds[3] < -85.06)
        ):
            warnings.warn(
                "Adjusting dataset latitudes to avoid re-projection overflow",
                UserWarning,
            )
            src_bounds[1] = min(src_bounds[1], 85.06)
            src_bounds[3] = max(src_bounds[3], -85.06)
            w = windows.from_bounds(*src_bounds, transform=src_dst.transform)
            src_height = round(w.height)
            src_width = round(w.width)

        dst_transform, _, _ = calculate_default_transform(
            src_dst.crs, dst_crs, src_width, src_height, *src_bounds
        )

    else:
        dst_transform = src_dst.transform

    # 2. adjust output bounds if needed
    # If bounds window is aligned with the dataset internal tile we align the bounds with the pixels.
    # This is to limit the number of internal block fetched.
    if _requested_tile_aligned_with_internal_tile(src_dst, bounds, bounds_crs=dst_crs):
        # Get Window for the input bounds
        # e.g Window(col_off=17920.0, row_off=11007.999999999998, width=255.99999999999636, height=256.0000000000018)
        col_off, row_off, w, h = windows.from_bounds(
            *bounds, transform=dst_transform
        ).flatten()

        # Round Window
        w = windows.Window(
            round(col_off, window_precision),
            round(row_off, window_precision),
            round(w, window_precision),
            round(h, window_precision),
        )

        # Get Bounds for the rounded window
        bounds = src_dst.window_bounds(w)

    elif align_bounds_with_dataset:
        window = _round_window(windows.from_bounds(*bounds, transform=dst_transform))
        bounds = windows.bounds(window, dst_transform)

    w, s, e, n = bounds

    # 3. Calculate the VRT Height/Width
    # When no output size (resolution) - Use Dataset Resolution
    # NOTE: When we don't `fix` the output width/height, we're using the reprojected dataset resolution
    # to calculate what is the size/transform of the VRT
    w_res = dst_transform.a
    h_res = dst_transform.e

    # NOTE: When we have desired output height/width, we can use them to
    # calculate the output size/transform. The VRT resolution will be aligned with the desired
    # output resolution (if not bigger)
    if height or width:
        if not height or not width:
            # get the size's ratio of the reprojected dataset
            _w = max(1, round((e - w) / w_res))
            _h = max(1, round((s - n) / h_res))
            ratio = _h / _w
            if width:
                height = math.ceil(width * ratio)
            else:
                width = math.ceil(height / ratio)

        output_transform = from_bounds(w, s, e, n, width, height)

        # NOTE: Here we check if the Output Resolution is higher thant the dataset resolution (OverZoom)
        # When not over-zooming we don't want to use the output Width/Height to calculate the transform
        # See issues https://github.com/cogeotiff/rio-tiler/pull/648
        if abs(dst_transform.a) > abs(output_transform.a):
            w_res = output_transform.a

        if abs(dst_transform.e) > abs(output_transform.e):
            h_res = output_transform.e

    vrt_width = max(1, round((e - w) / w_res))
    vrt_height = max(1, round((s - n) / h_res))
    vrt_transform = from_bounds(w, s, e, n, vrt_width, vrt_height)
    return vrt_transform, vrt_width, vrt_height


def has_alpha_band(src_dst: DatasetReader | DatasetWriter | WarpedVRT) -> bool:
    """Check for alpha band or mask in source."""
    if (
        any(MaskFlags.alpha in flags for flags in src_dst.mask_flag_enums)
        or ColorInterp.alpha in src_dst.colorinterp
    ):
        return True
    return False


def has_mask_band(src_dst: DatasetReader | DatasetWriter | WarpedVRT) -> bool:
    """Check for mask band in source."""
    if any(
        (MaskFlags.per_dataset in flags and MaskFlags.alpha not in flags)
        for flags in src_dst.mask_flag_enums
    ):
        return True
    return False


def non_alpha_indexes(src_dst: DatasetReader | DatasetWriter | WarpedVRT) -> tuple:
    """Return indexes of non-alpha bands."""
    return tuple(
        b
        for ix, b in enumerate(src_dst.indexes)
        if (
            src_dst.mask_flag_enums[ix] is not MaskFlags.alpha
            and src_dst.colorinterp[ix] is not ColorInterp.alpha
        )
    )


def linear_rescale(
    image: numpy.ndarray,
    in_range: IntervalTuple,
    out_range: IntervalTuple = (0, 255),
) -> numpy.ndarray:
    """Apply linear rescaling to a numpy array.

    Args:
        image (numpy.ndarray): array to rescale.
        in_range (tuple): array min/max value to rescale from.
        out_range (tuple, optional): output min/max bounds to rescale to. Defaults to `(0, 255)`.

    Returns:
        numpy.ndarray: linear rescaled array.

    """
    imin, imax = in_range
    omin, omax = out_range
    im = numpy.clip(image, imin, imax, dtype=numpy.float64) - imin
    im = im / numpy.float64(imax - imin)
    return im * (omax - omin) + omin


def _requested_tile_aligned_with_internal_tile(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    bounds: BBox,
    bounds_crs: CRS = WEB_MERCATOR_CRS,
) -> bool:
    """Check if tile is aligned with internal tiles."""
    if src_dst.block_shapes and src_dst.block_shapes[0][1] == src_dst.width:
        return False

    if src_dst.crs != bounds_crs:
        return False

    col_off, row_off, w, h = windows.from_bounds(
        *bounds, transform=src_dst.transform
    ).flatten()

    if round(w) % 64 and round(h) % 64:
        return False

    if (src_dst.width - round(col_off)) % 64:
        return False

    if (src_dst.height - round(row_off)) % 64:
        return False

    return True


def render(
    data: numpy.ndarray,
    mask: numpy.ndarray | None = None,
    img_format: str = "PNG",
    colormap: ColorMapType | None = None,
    **creation_options: Any,
) -> bytes:
    """Translate numpy.ndarray to image bytes.

    Args:
        data (numpy.ndarray): Image array to encode.
        mask (numpy.ndarray, optional): Mask array.
        img_format (str, optional): Image format. See: for the list of supported format by GDAL: https://www.gdal.org/formats_list.html. Defaults to `PNG`.
        colormap (dict or sequence, optional): RGBA Color Table dictionary or sequence.
        creation_options (optional): Image driver creation options to forward to GDAL.

    Returns
        bytes: image body.

    Examples:
        >>> with Reader("my_tif.tif") as src:
            img = src.preview()
            with open('test.jpg', 'wb') as f:
                f.write(render(img.data, img.mask, img_format="jpeg"))


    """
    img_format = img_format.upper()

    if len(data.shape) < 3:
        data = numpy.expand_dims(data, axis=0)

    input_range = dtype_ranges[str(data.dtype)]
    if colormap:
        data, alpha = apply_cmap(data, colormap)

        # We take both the input mask and the alpha from the colormap
        # if input mask is not provided then we assume output is wanted without alpha band
        # this can be seen as a bug but at the time of writing we assume it's a feature.
        if mask is not None:
            output_range = dtype_ranges[str(data.dtype)]
            mask = numpy.where(mask != input_range[0], alpha, output_range[0]).astype(
                data.dtype
            )

    # WEBP doesn't support 1band dataset so we must hack to create a RGB dataset
    if img_format == "WEBP" and data.shape[0] == 1:
        data = numpy.repeat(data, 3, axis=0)

    if img_format == "PNG" and data.dtype == "uint16" and mask is not None:
        # By rio-tiler design, mask should always be between 0 and 255
        mask = linear_rescale(mask, (0, 255), (0, 65535)).astype("uint16")

    elif img_format == "JPEG":
        mask = None

    elif img_format == "NPY":
        # If mask is not None we add it as the last band
        if mask is not None:
            m = numpy.expand_dims(mask, axis=0)
            data = numpy.concatenate((data, m))

        with BytesIO() as bio:
            numpy.save(bio, data)
            return bio.getvalue()

    elif img_format == "NPZ":
        with BytesIO() as bio:
            if mask is not None:
                numpy.savez_compressed(bio, data=data, mask=mask)
            else:
                numpy.savez_compressed(bio, data=data)

            return bio.getvalue()

    count, height, width = data.shape

    output_profile = {
        "driver": img_format,
        "dtype": data.dtype,
        "count": count + 1 if mask is not None else count,
        "height": height,
        "width": width,
    }
    output_profile.update(creation_options)

    try:
        # NOTE: rasterio datasets enter a GDAL env in `__enter__` but won't exit
        # it if `close()` raises (e.g. PNG driver errors raised at CreateCopy time),
        # which would leak a global env. We make sure an env exists beforehand.
        with warnings.catch_warnings(), rasterio.env.env_ctx_if_needed():
            warnings.filterwarnings(
                "ignore",
                category=NotGeoreferencedWarning,
                module="rasterio",
            )
            with MemoryFile() as memfile:
                with memfile.open(**output_profile) as dst:
                    dst.write(data, indexes=list(range(1, count + 1)))

                    # Use Mask as an alpha band
                    if mask is not None:
                        if ColorInterp.alpha not in dst.colorinterp:
                            dst.colorinterp = *dst.colorinterp[:-1], ColorInterp.alpha

                        dst.write(mask.astype(data.dtype), indexes=count + 1)

                return memfile.read()

    except Exception as e:
        raise InvalidFormat(
            f"Could not encode array of shape ({count},{height},{width}) and of datatype `{data.dtype}` using {img_format} driver"
        ) from e


def mapzen_elevation_rgb(data: numpy.ndarray) -> numpy.ndarray:
    """Encode elevation value to RGB values compatible with Mapzen tangram.

    Args:
        data (numpy.ndarray): Image array to encode.

    Returns
        numpy.ndarray: Elevation encoded in a RGB array.

    """
    data = numpy.clip(data + 32768.0, 0.0, 65535.0)
    r = (data / 256).astype(numpy.uint8)
    g = (data % 256).astype(numpy.uint8)
    b = ((data * 256) % 256).astype(numpy.uint8)
    return numpy.stack([r, g, b])


def pansharpening_brovey(
    rgb: numpy.ndarray, pan: numpy.ndarray, weight: float, pan_dtype: str
) -> numpy.ndarray:
    """Apply Brovey pansharpening method.

    Brovey Method: Each resampled, multispectral pixel is
    multiplied by the ratio of the corresponding
    panchromatic pixel intensity to the sum of all the
    multispectral intensities.

    Original code from https://github.com/mapbox/rio-pansharpen

    """

    def _calculateRatio(
        rgb: numpy.ndarray, pan: numpy.ndarray, weight: float
    ) -> numpy.ndarray:
        return pan / ((rgb[0] + rgb[1] + rgb[2] * weight) / (2 + weight))

    with numpy.errstate(invalid="ignore", divide="ignore"):
        ratio = _calculateRatio(rgb, pan, weight)
        result = ratio * rgb
        numpy.clip(result, 0, numpy.iinfo(pan_dtype).max, out=result)
        return result.astype(pan_dtype)


def _convert_to_raster_space(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    poly_coordinates: list,
    op: Callable[[float], Any] | None = None,
) -> list[str]:
    # NOTE: we could remove this once we have rasterio >= 1.4.2
    op = op or numpy.floor
    polygons = []
    for point in poly_coordinates:
        xs, ys = zip(*coords(point))
        src_y, src_x = rowcol(src_dst.transform, xs, ys, op=op)
        polygon = ", ".join([f"{int(x)} {int(y)}" for x, y in list(zip(src_x, src_y))])
        polygons.append(f"({polygon})")

    return polygons


def create_cutline(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    geometry: dict,
    geometry_crs: CRS = None,
    op: Callable[[float], Any] | None = None,
) -> str:
    """
    Create WKT Polygon Cutline for GDALWarpOptions.

    Ref: https://gdal.org/api/gdalwarp_cpp.html?highlight=vrt#_CPPv415GDALWarpOptions

    Args:
        src_dst (rasterio.io.DatasetReader or rasterio.io.DatasetWriter or rasterio.vrt.WarpedVRT): Rasterio dataset.
        geometry (dict): GeoJSON feature or GeoJSON geometry. By default the coordinates are considered to be in the dataset CRS. Use `geometry_crs` to set a specific CRS.
        geometry_crs (rasterio.crs.CRS, optional): Input geometry Coordinate Reference System
    Returns:
        str: WKT geometry in form of `POLYGON ((x y, x y, ...)))

    """
    geometry = _validate_shape_input(geometry)
    geom_type = geometry["type"]

    if geometry_crs:
        geometry = transform_geom(geometry_crs, src_dst.crs, geometry)

    if geom_type == "Polygon":
        polys = ",".join(_convert_to_raster_space(src_dst, geometry["coordinates"], op))
        wkt = f"POLYGON ({polys})"

    elif geom_type == "MultiPolygon":
        multi_polys = []
        for poly in geometry["coordinates"]:
            polys = ",".join(_convert_to_raster_space(src_dst, poly, op))
            multi_polys.append(f"({polys})")
        str_multipoly = ",".join(multi_polys)
        wkt = f"MULTIPOLYGON ({str_multipoly})"

    else:
        raise RioTilerError(
            "Invalid geometry type: {geom_type}. Should be Polygon or MultiPolygon"
        )

    return wkt


def _array_gdal_name(data: numpy.ndarray) -> str:
    """Return GDAL MEM dataset name."""
    if len(data.shape) == 2:
        count = 1
        height = data.shape[0]
        width = data.shape[1]
    else:
        count = data.shape[0]
        height = data.shape[1]
        width = data.shape[2]

    info = {
        "DATAPOINTER": data.__array_interface__["data"][0],
        "PIXELS": width,
        "LINES": height,
        "BANDS": count,
        "DATATYPE": _gdal_typename(data.dtype.name),
    }
    # ref: https://github.com/rasterio/rasterio/pull/2512
    strides = data.__array_interface__.get("strides", None)
    if strides is not None:
        if len(strides) == 2:
            lineoffset, pixeloffset = strides
            info.update(LINEOFFSET=lineoffset, PIXELOFFSET=pixeloffset)
        else:
            bandoffset, lineoffset, pixeloffset = strides
            info.update(
                BANDOFFSET=bandoffset, LINEOFFSET=lineoffset, PIXELOFFSET=pixeloffset
            )

    dataset_options = ",".join(f"{name}={val}" for name, val in info.items())
    return f"MEM:::{dataset_options}"


def resize_array(
    data: numpy.ndarray,
    height: int,
    width: int,
    resampling_method: RIOResampling = "nearest",
) -> numpy.ndarray:
    """resize array to a given height and width."""
    out_shape: int | tuple[int, int] | tuple[int, int, int]
    if len(data.shape) == 2:
        out_shape = (height, width)
    else:
        out_shape = (data.shape[0], height, width)

    datasetname = _array_gdal_name(data)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            category=NotGeoreferencedWarning,
            module="rasterio",
        )
        with rasterio.Env(GDAL_MEM_ENABLE_OPEN=True):
            with rasterio.open(datasetname, "r+") as src:
                # if a 2D array is passed, using indexes=1 makes sure we return an 2D array
                indexes = 1 if len(data.shape) == 2 else None
                return src.read(
                    out_shape=out_shape,
                    indexes=indexes,
                    resampling=Resampling[resampling_method],
                )


def normalize_bounds(bounds: BBox) -> BBox:
    """Return BBox in correct minx, miny, maxx, maxy order."""
    return (
        min(bounds[0], bounds[2]),
        min(bounds[1], bounds[3]),
        max(bounds[0], bounds[2]),
        max(bounds[1], bounds[3]),
    )


def has_undefined_extent(bounds: Sequence[float]) -> bool:
    """Check if bounds returned by `rasterio.warp.transform_bounds` have an undefined extent.

    When none of the points can be transformed (e.g. far outside the validity area
    of a UTM zone), `transform_bounds` returns `NaN` or `(inf, inf, inf, inf)`.

    NOTE: bounds with only some infinite values (e.g. bounds containing a pole)
    have a defined (infinite) extent.

    """
    w, s, e, n = bounds
    return bool(numpy.isnan([w, s, e, n, e - w, n - s]).any())


def _validate_shape_input(shape: dict) -> dict:
    """Ensure input shape is valid and reduce features to geometry"""

    if "geometry" in shape:
        shape = shape["geometry"]

    if not is_valid_geom(shape):
        raise RioTilerError("Invalid geometry")

    return shape


def cast_to_sequence(val: Any | None = None) -> Sequence:
    """Cast input to sequence if not Tuple of List."""
    if val is not None and not isinstance(val, (list, tuple)):
        val = (val,)

    return val


def _authority_info(crs: CRS) -> tuple[str, str, str] | None:
    """Convert CRS to URI.

    Code adapted from https://github.com/developmentseed/morecantile/blob/1829fe12408e4a1feee7493308f3f02257ef4caf/morecantile/models.py#L148-L161
    """
    # attempt to grab the authority, version, and code from the CRS
    if authority_code := crs.to_authority(confidence_threshold=70):
        version = "0"
        authority, code = authority_code
        # if we have a version number in the authority, split it out
        if "_" in authority:
            authority, version = authority.split("_")

        return authority, version, code

    return None


# `to_authority` is slow for CRS without EPSG code
# WKT2 as key, CRS equality and WKT1 ignore the authority identifiers
_cached_authority_info = cached(  # type: ignore
    LRUCache(maxsize=512),
    key=lambda crs: crs.to_wkt(version="WKT2_2019"),
    lock=Lock(),
)(_authority_info)


def _CRS_authority_info(crs: CRS) -> tuple[str, str, str] | None:
    """Get the authority, version and code of a CRS."""
    # CRS created from an EPSG code: rasterio returns the code directly
    # Ref: https://github.com/rasterio/rasterio/pull/3216
    if getattr(crs, "_epsg", None) is not None:
        return _authority_info(crs)

    return _cached_authority_info(crs)


def CRS_to_uri(crs: CRS) -> str | None:
    """Convert CRS to URI."""
    if info := _CRS_authority_info(crs):
        authority, version, code = info

        return f"http://www.opengis.net/def/crs/{authority}/{version}/{code}"

    return None


def CRS_to_urn(crs: CRS) -> str | None:
    """Convert CRS to URN."""
    if info := _CRS_authority_info(crs):
        authority, version, code = info
        if version == "0":
            version = ""

        return f"urn:ogc:def:crs:{authority}:{version}:{code}"

    return None


def inherit_rasterio_env(f: Callable[_P, _R]) -> Callable[_P, _R]:
    """Wrap a function to run in a rasterio environment like the current one.

    This differs from the function `rasterio.env.ensure_env_with_credentials` in
    that this function copies the rasterio environment active at the time this
    function is invoked, rather than at the time the wrapped function is
    invoked. This enables replicating the environment from the thread active at
    the time this function is invoked to the thread active at the time the
    wrapped function is invoked.

    Args:
        f: The function to wrap.

    Returns:
        Callable[P, R]: A function wrapping ``f`` that executes ``f`` within a
            rasterio environment configured identically to the rasterio
            environment active at the time this wrapper is created.  Returns
            ``f`` unwrapped if no rasterio environment is active when this
            function is called.
    """
    if (env := rasterio.env.getenv() if rasterio.env.hasenv() else None) is None:
        return f

    @wraps(f)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with rasterio.Env():
            rasterio.env.setenv(**env)
            return f(*args, **kwargs)

    return wrapper


async def run_sync(func: Callable[_P, _R], *args: _P.args, **kwargs: _P.kwargs) -> _R:
    """Run a blocking function in a worker thread to avoid blocking the event loop.

    rasterio's GDAL environment is thread-local, so options from an active
    `rasterio.Env` are re-applied in the worker thread.
    """
    return await asyncio.to_thread(inherit_rasterio_env(func), *args, **kwargs)


# This code is copied from marblecutter
#  https://github.com/mojodna/marblecutter/blob/master/marblecutter/stats.py
# License:
# Original work Copyright 2016 Stamen Design
# Modified work Copyright 2016-2017 Seth Fitzsimmons
# Modified work Copyright 2016 American Red Cross
# Modified work Copyright 2016-2017 Humanitarian OpenStreetMap Team
# Modified work Copyright 2017 Mapzen
class Timer(object):
    """Time a code block."""

    def __enter__(self):
        """Starts timer."""
        self.start = time.time()
        return self

    def __exit__(self, ty, val, tb):
        """Stops timer."""
        self.end = time.time()
        self.elapsed = self.end - self.start

    @property
    def from_start(self):
        """Return time elapsed from start."""
        return time.time() - self.start


def _check_geographic_bounds(bounds: BBox, xres: float, yres: float) -> bool:
    """Check if the bounds are within valid Geographic coordinates and tolerate float residue.

    Ref: https://github.com/cogeotiff/rio-tiler/pull/994
    """

    def _below(value: float, limit: float) -> bool:
        """Return True if value is under limit, ignoring float representation noise."""
        return value < limit and not math.isclose(value, limit)

    def _above(value: float, limit: float) -> bool:
        """Return True if value is over limit, ignoring float representation noise."""
        return value > limit and not math.isclose(value, limit)

    minx, miny, maxx, maxy = bounds
    if (
        _below(minx + xres / 2, -180.0)
        or _below(miny + yres / 2, -90.0)
        or _above(maxx - xres / 2, 180.0)
        or _above(maxy - yres / 2, 90.0)
    ):
        return False

    return True


def output_size(
    *,
    dataset_height: float | int,
    dataset_width: float | int,
    output_height: int | None = None,
    output_width: int | None = None,
    max_size: int | None = None,
) -> tuple[int, int]:
    """Output height and width."""
    if max_size and (output_height or output_width):
        warnings.warn(
            "'max_size' will be ignored with with 'height' or 'width' set.",
            UserWarning,
        )
        max_size = None

    # Case 1: `max_size` is set,
    # compute output shape based on it,
    # respecting aspect ratio of the dataset shape
    if max_size:
        output_height, output_width = _get_width_height(
            max_size,
            round(dataset_height),
            round(dataset_width),
        )

    # Case 2: One of output width/height is missing,
    # compute it but keep the aspect ratio from the dataset shape
    elif has_width_or_height(output_width, output_height):
        ratio = dataset_height / dataset_width
        if output_width:
            output_height = math.ceil(output_width * ratio)
        else:
            output_width = math.ceil(output_height / ratio)

    # Case 3: max_size is not set and both output_height and output_width are provided,
    # keep them as is.
    output_height = cast(int, output_height or round(dataset_height))
    output_width = cast(int, output_width or round(dataset_width))

    return max(1, output_height), max(1, output_width)


def window_from_bounds(
    left: float,
    bottom: float,
    right: float,
    top: float,
    *,
    transform: Affine,
) -> windows.Window:
    """Get the window covering the input bounds, for any (rotated) affine transform.

    NOTE: rasterio's `windows.from_bounds` divides by `transform.a` which is 0 for
    a 90° rotation, so we project the 4 bounds corners into pixel space instead.

    """
    # NOTE: rasterio checks the bounds direction against the sign of `transform.a`/`transform.e`,
    # which only works for north-up transforms. Bounds are in map coordinates so we check them directly.
    if left > right or bottom > top:
        raise WindowError("Bounds are inverted (left > right or bottom > top)")

    inv_transform = ~transform
    cols, rows = zip(
        *[
            inv_transform * (x, y)
            for x, y in ((left, bottom), (left, top), (right, bottom), (right, top))
        ]
    )
    return windows.Window(
        col_off=min(cols),
        row_off=min(rows),
        width=max(cols) - min(cols),
        height=max(rows) - min(rows),
    )


def estimate_output(
    *,
    dataset_crs: CRS,
    dataset_transform: Affine,
    output_bounds: BBox,
    output_crs: CRS,
    output_height: int | None = None,
    output_width: int | None = None,
    max_size: int | None = None,
) -> tuple[int, int, BBox]:
    """Estimate output shape and bounds."""
    # 1. Estimate output dimensions
    # NOTE: dataset pixel size along the X/Y axes, valid for rotated transforms (equals `|a|`/`|e|` when north-up)
    x_res = math.hypot(dataset_transform.a, dataset_transform.b)
    y_res = math.hypot(dataset_transform.d, dataset_transform.e)

    # Reprojection needed
    if output_crs != dataset_crs:
        # Reproject output bbox to dataset CRS
        output_bounds = transform_bounds(
            output_crs, dataset_crs, *output_bounds, densify_pts=21
        )

        # NOTE: the bbox can't be transformed when it's outside the validity
        # area of the dataset CRS (e.g. far from a UTM zone)
        if has_undefined_extent(output_bounds):
            raise ValueError("Input BBOX and dataset's bounds do not intersect")

        # Compute native output shape in dataset resolution/CRS
        native_src_w = max(1, round((output_bounds[2] - output_bounds[0]) / x_res))
        native_src_h = max(1, round((output_bounds[3] - output_bounds[1]) / y_res))

        # Compute output shape in output CRS
        _, width, height = calculate_default_transform(
            dataset_crs, output_crs, native_src_w, native_src_h, *output_bounds
        )

    # No reprojection needed
    else:
        # Compute output shape in dataset resolution/CRS
        width = max(1, round((output_bounds[2] - output_bounds[0]) / x_res))
        height = max(1, round((output_bounds[3] - output_bounds[1]) / y_res))

    output_height, output_width = output_size(
        dataset_height=height,
        dataset_width=width,
        output_height=output_height,
        output_width=output_width,
        max_size=max_size,
    )

    return output_height, output_width, output_bounds
