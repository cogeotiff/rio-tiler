"""rio-tiler.reader: low level reader."""

import contextlib
import warnings
from collections.abc import Callable
from typing import TypedDict, cast

import numpy
from affine import Affine
from rasterio import windows
from rasterio.crs import CRS
from rasterio.dtypes import dtype_ranges
from rasterio.enums import ColorInterp, MaskFlags, Resampling
from rasterio.io import DatasetReader, DatasetWriter
from rasterio.transform import array_bounds, rowcol
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform as transform_coords
from rasterio.warp import transform_bounds

from rio_tiler.constants import MAX_ARRAY_SIZE, WGS84_CRS
from rio_tiler.errors import (
    InvalidBufferSize,
    MaxArraySizeError,
    PointOutsideBounds,
    TileOutsideBounds,
)
from rio_tiler.models import ImageData, PointData
from rio_tiler.types import BBox, Indexes, NoData, RIOResampling, WarpResampling
from rio_tiler.utils import _requested_tile_aligned_with_internal_tile as is_aligned
from rio_tiler.utils import (
    _round_window,
    cast_to_sequence,
    get_vrt_transform,
    has_alpha_band,
    non_alpha_indexes,
    output_size,
)


class Options(TypedDict, total=False):
    """Reader Options."""

    nodata: NoData | None
    vrt_options: dict | None
    resampling_method: RIOResampling | None
    reproject_method: WarpResampling | None
    unscale: bool | None
    post_process: Callable[[numpy.ma.MaskedArray], numpy.ma.MaskedArray] | None


def _apply_buffer(
    buffer: float,
    bounds: BBox,
    height: int,
    width: int,
) -> tuple[BBox, int, int]:
    """Apply buffer on bounds."""
    x_res = (bounds[2] - bounds[0]) / width
    y_res = (bounds[3] - bounds[1]) / height

    # apply buffer to bounds
    bounds = (
        bounds[0] - x_res * buffer,
        bounds[1] - y_res * buffer,
        bounds[2] + x_res * buffer,
        bounds[3] + y_res * buffer,
    )

    # new output size
    height += int(buffer * 2)
    width += int(buffer * 2)

    return bounds, height, width


def read(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    dst_crs: CRS | None = None,
    height: int | None = None,
    width: int | None = None,
    max_size: int | None = None,
    indexes: Indexes | None = None,
    window: windows.Window | None = None,
    nodata: NoData | None = None,
    vrt_options: dict | None = None,
    out_dtype: str | numpy.dtype | None = None,
    resampling_method: RIOResampling = "nearest",
    reproject_method: WarpResampling = "nearest",
    unscale: bool = False,
    post_process: Callable[[numpy.ma.MaskedArray], numpy.ma.MaskedArray] | None = None,
) -> ImageData:
    """Low level read function.

    Args:
        src_dst (rasterio.io.DatasetReader or rasterio.io.DatasetWriter or rasterio.vrt.WarpedVRT): Rasterio dataset.
        dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system.
        height (int, optional): Output height of the image.
        width (int, optional): Output width of the image.
        max_size (int, optional): Limit output size image if not width and height.
        indexes (sequence of int or int, optional): Band indexes.
        window (rasterio.windows.Window, optional): Window to read.
        nodata (int or float, optional): Overwrite dataset internal nodata value.
        vrt_options (dict, optional): Options to be passed to the rasterio.warp.WarpedVRT class.
        resampling_method (RIOResampling, optional): RasterIO resampling algorithm. Defaults to `nearest`.
        reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.
        unscale (bool, optional): Apply dataset's 'scales' and 'offsets' on output data value. Defaults to `False`.
        post_process (callable, optional): Function to apply on output data and mask values.

    Returns:
        ImageData

    """
    indexes = cast_to_sequence(indexes)

    io_resampling = Resampling[resampling_method]
    warp_resampling = Resampling[reproject_method]

    nodata = nodata if nodata is not None else src_dst.nodata

    dst_crs = dst_crs or src_dst.crs
    with contextlib.ExitStack() as ctx:
        # Use WarpedVRT when Re-projection or User VRT Option (cutline)
        if (dst_crs != src_dst.crs) or vrt_options:
            vrt_params = {
                "crs": dst_crs,
                "add_alpha": True,
                "resampling": warp_resampling,
                "dtype": src_dst.dtypes[0],
            }

            if nodata is not None:
                vrt_params.update(
                    {
                        "nodata": nodata,
                        "add_alpha": False,
                        "src_nodata": nodata,
                    }
                )

            if has_alpha_band(src_dst):
                vrt_params.update({"add_alpha": False})

            if vrt_options:
                vrt_params.update(**vrt_options)

            # TODO: Check if we fetch the Overviews when not using transform
            dataset = ctx.enter_context(WarpedVRT(src_dst, **vrt_params))

        else:
            dataset = src_dst

        if indexes is None:
            indexes = non_alpha_indexes(dataset)

        # Validate indexes against the source dataset before any `idx - 1` lookup
        # (dtypes, mask_flag_enums, ...). Same error as rasterio's `dataset.read()`.
        # NOTE: WarpedVRTs (ours or the GCPS one from the Reader) can have an extra
        # alpha band (`add_alpha=True`) which should not be reachable with user indexes.
        count = getattr(src_dst, "src_dataset", src_dst).count
        if invalid := [idx for idx in indexes if not 1 <= idx <= count]:
            raise IndexError(
                f"band index {invalid[0]} out of range (not in {tuple(range(1, count + 1))})"
            )

        max_height, max_width = dataset.height, dataset.width

        boundless = False
        if window:
            if isinstance(window, tuple):
                window = windows.Window.from_slices(
                    *window, height=dataset.height, width=dataset.width, boundless=True
                )

            (row_start, row_stop), (col_start, col_stop) = window.toranges()
            if (
                min(col_start, row_start) < 0
                or col_stop > dataset.width
                or row_stop > dataset.height
            ):
                boundless = True

            max_height, max_width = window.height, window.width

        height, width = output_size(
            dataset_height=max_height,
            dataset_width=max_width,
            output_height=height,
            output_width=width,
            max_size=max_size,
        )

        itemsize = numpy.dtype(out_dtype or dataset.dtypes[indexes[0] - 1]).itemsize
        if len(indexes) * height * width * itemsize > MAX_ARRAY_SIZE:
            raise MaxArraySizeError(
                f"Maximum array limit {MAX_ARRAY_SIZE} reached, trying to put Array of {(len(indexes), height, width)} in memory."
            )

        src_colorinterp = src_dst.colorinterp
        dst_colorinterp = dataset.colorinterp

        alpha_mask: numpy.ndarray | None = None
        if ColorInterp.alpha in dst_colorinterp and nodata is None:
            # If dataset has an alpha band we need to get the mask using the alpha band index
            # and then split the data and mask values
            alpha_idx = dst_colorinterp.index(ColorInterp.alpha) + 1

            # Read Data and Mask separately
            # Special case (see https://github.com/rasterio/rasterio/issues/2798)
            if dataset.dtypes[alpha_idx - 1] != dataset.dtypes[indexes[0] - 1]:
                values = dataset.read(
                    indexes=indexes,
                    window=window,
                    out_shape=((len(indexes), height, width)),
                    resampling=io_resampling,
                    boundless=boundless,
                    out_dtype=out_dtype,
                )
                alpha_mask = dataset.read(
                    indexes=alpha_idx,
                    window=window,
                    out_shape=(height, width),
                    resampling=io_resampling,
                    boundless=boundless,
                    out_dtype=out_dtype,
                )

            else:
                idx = tuple(indexes) + (alpha_idx,)
                values = dataset.read(
                    indexes=idx,
                    window=window,
                    out_shape=(len(idx), height, width),
                    resampling=io_resampling,
                    boundless=boundless,
                    out_dtype=out_dtype,
                )
                values, alpha_mask = values[:-1], values[-1]

            data = numpy.ma.MaskedArray(values)

            _, opaque = dtype_ranges[str(values.dtype)]
            # There is a bug somewhere in rasterio/gdal that transform internal `mask`
            # to alpha but with values from 0 to 255 instead of min/max datatype
            if ColorInterp.alpha not in src_colorinterp and alpha_mask.max() == 255:
                opaque = 255

            data.mask = alpha_mask != opaque

            # NOTE:  If the original dataset doesn't have an alpha band we set the `alpha_mask`
            # to None as it means that the alpha band is only used for masking the output of the WarpedVRT
            # and not as a real alpha band in the original dataset
            if ColorInterp.alpha not in src_colorinterp:
                alpha_mask = None

        else:
            # When the dataset mask only comes from the nodata value, we don't need
            # rasterio to read it because we re-create it from the data below.
            # Reading it can be really slow with WarpedVRT because GDAL reads the
            # mask band by band, which doesn't use the VRT's whole-dataset warp path.
            nodata_mask_only = (
                nodata is not None
                and dataset.nodata is not None
                and numpy.array_equal(dataset.nodata, nodata, equal_nan=True)
                and all(
                    dataset.mask_flag_enums[idx - 1] == [MaskFlags.nodata]
                    for idx in indexes
                )
            )

            data = dataset.read(
                indexes=indexes,
                window=window,
                out_shape=(len(indexes), height, width),
                resampling=io_resampling,
                boundless=boundless,
                masked=not nodata_mask_only,
                fill_value=None if nodata_mask_only and not boundless else nodata,
                out_dtype=out_dtype,
            )
            if nodata_mask_only:
                data = numpy.ma.MaskedArray(data, fill_value=nodata)

            # if data has Nodata then we simply make sure the mask == the nodata
            if nodata is not None:
                if numpy.isnan(nodata):
                    data.mask = numpy.isnan(data.data)
                else:
                    data.mask = data.data == nodata

        stats = []
        for ix in indexes:
            tags = dataset.tags(ix)
            if all(stat in tags for stat in ["STATISTICS_MINIMUM", "STATISTICS_MAXIMUM"]):
                stat_min = float(tags.get("STATISTICS_MINIMUM"))
                stat_max = float(tags.get("STATISTICS_MAXIMUM"))
                stats.append((stat_min, stat_max))

        # We only add dataset statistics if we have them for all the indexes
        dataset_statistics = stats if len(stats) == len(indexes) else None

        if unscale:
            scales = numpy.array(dataset.scales)[numpy.array(indexes) - 1]
            offsets = numpy.array(dataset.offsets)[numpy.array(indexes) - 1]
            data = cast(
                numpy.ma.MaskedArray,
                data.astype("float32", casting="unsafe"),
            )

            numpy.multiply(data, scales.reshape((-1, 1, 1)), out=data, casting="unsafe")
            numpy.add(data, offsets.reshape((-1, 1, 1)), out=data, casting="unsafe")

            # apply dataset's scale/offsets to stats
            if dataset_statistics:
                stats_array = numpy.array(dataset_statistics)
                numpy.multiply(
                    stats_array,
                    scales.reshape((-1, 1)),
                    out=stats_array,
                    casting="unsafe",
                )
                numpy.add(
                    stats_array,
                    offsets.reshape((-1, 1)),
                    out=stats_array,
                    casting="unsafe",
                )
                dataset_statistics = [tuple(s) for s in stats_array.tolist()]

        if post_process:
            data = post_process(data)

        out_bounds = (
            windows.bounds(window, dataset.transform) if window else dataset.bounds
        )

        # Window transform scaled to the output shape (keeps rotation/shear terms)
        out_transform = (
            windows.transform(window, dataset.transform) if window else dataset.transform
        ) @ Affine.scale(max_width / width, max_height / height)

        return ImageData(
            data,
            bounds=out_bounds,
            crs=dataset.crs,
            transform=out_transform,
            band_names=[f"b{idx}" for idx in indexes],
            band_descriptions=[
                dataset.descriptions[ix - 1] or f"b{idx}" for idx in indexes
            ],
            dataset_statistics=dataset_statistics,
            metadata=dataset.tags(),
            nodata=nodata,
            alpha_mask=alpha_mask,
        )


# flake8: noqa: C901
def part(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    bounds: BBox,
    height: int | None = None,
    width: int | None = None,
    max_size: int | None = None,
    dst_crs: CRS | None = None,
    bounds_crs: CRS | None = None,
    indexes: Indexes | None = None,
    minimum_overlap: float | None = None,
    padding: int | None = None,
    buffer: float | None = None,
    nodata: NoData | None = None,
    vrt_options: dict | None = None,
    out_dtype: str | numpy.dtype | None = None,
    align_bounds_with_dataset: bool = False,
    resampling_method: RIOResampling = "nearest",
    reproject_method: WarpResampling = "nearest",
    unscale: bool = False,
    post_process: Callable[[numpy.ma.MaskedArray], numpy.ma.MaskedArray] | None = None,
) -> ImageData:
    """Read part of a dataset.

    Args:
        src_dst (rasterio.io.DatasetReader or rasterio.io.DatasetWriter or rasterio.vrt.WarpedVRT): Rasterio dataset.
        bounds (tuple): Output bounds (left, bottom, right, top). By default the coordinates are considered to be in either the dataset CRS or in the `dst_crs` if set. Use `bounds_crs` to set a specific CRS.
        height (int, optional): Output height of the image.
        width (int, optional): Output width of the image.
        max_size (int, optional): Limit output size image if not width and height.
        dst_crs (rasterio.crs.CRS, optional): Target coordinate reference system.
        bounds_crs (rasterio.crs.CRS, optional): Overwrite bounds Coordinate Reference System.
        indexes (sequence of int or int, optional): Band indexes.
        minimum_overlap (float, optional): Minimum % overlap for which to raise an error with dataset not covering enough of the tile.
        padding (int, optional): Padding to apply to each bbox edge. Helps reduce resampling artefacts along edges. Defaults to `0`.
        buffer (float, optional): Buffer to apply to each bbox edge. Defaults to `0.`.
        nodata (int or float, optional): Overwrite dataset internal nodata value.
        vrt_options (dict, optional): Options to be passed to the rasterio.warp.WarpedVRT class.
        align_bounds_with_dataset (bool): Align input bounds with dataset transform. Defaults to `False`.
        resampling_method (RIOResampling, optional): RasterIO resampling algorithm. Defaults to `nearest`.
        reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.
        unscale (bool, optional): Apply dataset's 'scales' and 'offsets' on output data value. Defaults to `False`.
        post_process (callable, optional): Function to apply on output data and mask values.

    Returns:
        ImageData

    """
    if buffer and buffer % 0.5:
        raise InvalidBufferSize(
            "`buffer` must be a multiple of `0.5` (e.g: 0.5, 1, 1.5, ...)."
        )

    padding = padding or 0
    dst_crs = dst_crs or src_dst.crs
    if bounds_crs and bounds_crs != dst_crs:
        bounds = transform_bounds(bounds_crs, dst_crs, *bounds, densify_pts=21)

    if minimum_overlap:
        src_bounds = transform_bounds(
            src_dst.crs, dst_crs, *src_dst.bounds, densify_pts=21
        )
        x_overlap = max(0, min(src_bounds[2], bounds[2]) - max(src_bounds[0], bounds[0]))
        y_overlap = max(0, min(src_bounds[3], bounds[3]) - max(src_bounds[1], bounds[1]))
        cover_ratio = (x_overlap * y_overlap) / (
            (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
        )

        if cover_ratio < minimum_overlap:
            raise TileOutsideBounds(
                "Dataset covers less than {:.0f}% of tile".format(cover_ratio * 100)
            )

    # Use WarpedVRT when Re-projection or User VRT Option (cutline)
    if (dst_crs != src_dst.crs) or vrt_options or isinstance(src_dst, WarpedVRT):
        window = None
        vrt_transform, vrt_width, vrt_height = get_vrt_transform(
            src_dst,
            bounds,
            height,
            width,
            dst_crs=dst_crs,
            align_bounds_with_dataset=align_bounds_with_dataset,
        )
        bounds = array_bounds(vrt_height, vrt_width, vrt_transform)

        height, width = output_size(
            dataset_height=vrt_height,
            dataset_width=vrt_width,
            output_height=height,
            output_width=width,
            max_size=max_size,
        )

        if buffer:
            bounds, height, width = _apply_buffer(buffer, bounds, height, width)

            # re-calculate the transform given the new bounds, height and width
            vrt_transform, vrt_width, vrt_height = get_vrt_transform(
                src_dst,
                bounds,
                height,
                width,
                dst_crs=dst_crs,
                align_bounds_with_dataset=align_bounds_with_dataset,
            )
            bounds = array_bounds(vrt_height, vrt_width, vrt_transform)

        if padding > 0 and not is_aligned(src_dst, bounds, bounds_crs=dst_crs):
            vrt_transform = vrt_transform @ Affine.translation(-padding, -padding)
            window = windows.Window(
                col_off=padding, row_off=padding, width=vrt_width, height=vrt_height
            )
            vrt_height = vrt_height + 2 * padding
            vrt_width = vrt_width + 2 * padding

        vrt_params = {
            "crs": dst_crs,
            "transform": vrt_transform,
            "width": vrt_width,
            "height": vrt_height,
            "dtype": src_dst.dtypes[0],
        }
        if vrt_options:
            vrt_params.update(**vrt_options)

        return read(
            src_dst,
            indexes=indexes,
            width=width,
            height=height,
            window=window,
            nodata=nodata,
            vrt_options=vrt_params,
            out_dtype=out_dtype,
            resampling_method=resampling_method,
            reproject_method=reproject_method,
            unscale=unscale,
            post_process=post_process,
        )

    # else no re-projection needed
    window = windows.from_bounds(*bounds, transform=src_dst.transform)
    if align_bounds_with_dataset:
        window = _round_window(window)
        bounds = windows.bounds(window, src_dst.transform)

    height, width = output_size(
        dataset_height=window.height,
        dataset_width=window.width,
        output_height=height,
        output_width=width,
        max_size=max_size,
    )

    if buffer:
        bounds, height, width = _apply_buffer(buffer, bounds, height, width)
        window = windows.from_bounds(*bounds, transform=src_dst.transform)

    if padding > 0 and not is_aligned(src_dst, bounds, bounds_crs=dst_crs):
        # For Padding we also use the buffer approach for non-VRT dataset
        pad_bounds, height, width = _apply_buffer(padding, bounds, height, width)
        window = windows.from_bounds(*pad_bounds, transform=src_dst.transform)

        img = read(
            src_dst,
            indexes=indexes,
            width=width,
            height=height,
            window=window,
            nodata=nodata,
            out_dtype=out_dtype,
            resampling_method=resampling_method,
            reproject_method=reproject_method,
            unscale=unscale,
            post_process=post_process,
        )

        return ImageData(
            img.array[:, padding:-padding, padding:-padding],
            bounds=bounds,
            crs=img.crs,
            transform=img.transform @ Affine.translation(padding, padding),
            band_names=img.band_names,
            band_descriptions=img.band_descriptions,
            dataset_statistics=img.dataset_statistics,
            metadata=img.metadata,
            nodata=img.nodata,
            alpha_mask=img.alpha_mask[padding:-padding, padding:-padding]
            if img.alpha_mask is not None
            else None,
        )

    return read(
        src_dst,
        indexes=indexes,
        width=width,
        height=height,
        window=window,
        nodata=nodata,
        out_dtype=out_dtype,
        resampling_method=resampling_method,
        reproject_method=reproject_method,
        unscale=unscale,
        post_process=post_process,
    )


def point(
    src_dst: DatasetReader | DatasetWriter | WarpedVRT,
    coordinates: tuple[float, float],
    indexes: Indexes | None = None,
    coord_crs: CRS = WGS84_CRS,
    nodata: NoData | None = None,
    vrt_options: dict | None = None,
    out_dtype: str | numpy.dtype | None = None,
    resampling_method: RIOResampling = "nearest",
    reproject_method: WarpResampling = "nearest",
    interpolate: bool = False,
    unscale: bool = False,
    post_process: Callable[[numpy.ma.MaskedArray], numpy.ma.MaskedArray] | None = None,
) -> PointData:
    """Read a pixel value for a point.

    Args:
        src_dst (rasterio.io.DatasetReader or rasterio.io.DatasetWriter or rasterio.vrt.WarpedVRT): Rasterio dataset.
        coordinates (tuple): Coordinates in form of (X, Y).
        indexes (sequence of int or int, optional): Band indexes.
        coord_crs (rasterio.crs.CRS, optional): Coordinate Reference System of the input coords. Defaults to `epsg:4326`.
        nodata (int or float, optional): Overwrite dataset internal nodata value.
        vrt_options (dict, optional): Options to be passed to the rasterio.warp.WarpedVRT class.
        resampling_method (RIOResampling, optional): RasterIO resampling algorithm. Only used when `interpolate=True`. Defaults to `nearest`.
        reproject_method (WarpResampling, optional): WarpKernel resampling algorithm. Defaults to `nearest`.
        interpolate (bool, optional): Interpolate pixels around the coordinates. Defaults to `False`.
        unscale (bool, optional): Apply dataset's 'scales' and 'offsets' on output data value. Defaults to `False`.
        post_process (callable, optional): Function to apply on output data and mask values.

    Returns:
        PointData

    """
    indexes = cast_to_sequence(indexes)

    with contextlib.ExitStack() as ctx:
        # Use WarpedVRT when User provided Nodata or VRT Option (cutline)
        if nodata is not None or vrt_options:
            vrt_params = {
                "add_alpha": True,
                "resampling": Resampling[reproject_method],
                "dtype": src_dst.dtypes[0],
            }
            nodata = nodata if nodata is not None else src_dst.nodata
            if nodata is not None:
                vrt_params.update(
                    {"nodata": nodata, "add_alpha": False, "src_nodata": nodata}
                )

            if has_alpha_band(src_dst):
                vrt_params.update({"add_alpha": False})

            if vrt_options:
                vrt_params.update(**vrt_options)

            dataset = ctx.enter_context(WarpedVRT(src_dst, **vrt_params))

        else:
            dataset = src_dst

        lon, lat = coordinates
        if coord_crs != dataset.crs:
            xs, ys = transform_coords(coord_crs, dataset.crs, [lon], [lat])
            lon, lat = xs[0], ys[0]

        dataset_min_lon, dataset_min_lat, dataset_max_lon, dataset_max_lat = (
            dataset.bounds
        )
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

        if interpolate:
            # Ref: https://github.com/cogeotiff/rio-tiler/issues/793
            # https://github.com/OSGeo/gdal/blob/a3d68b069e6b3676ba437faca5dca6ae2076ce24/swig/python/gdal-utils/osgeo_utils/samples/gdallocationinfo.py#L185-L197
            rows, cols = rowcol(dataset.transform, xs=[lon], ys=[lat], op=lambda x: x)
            row, col = float(rows[0]), float(cols[0])
            row_off, col_off = row - 0.5, col - 0.5

        else:
            if resampling_method != "nearest":
                warnings.warn(
                    f"{resampling_method} resampling will be ignored when `interpolate=False`.",
                    UserWarning,
                )

            row, col = dataset.index(lon, lat)
            row_off, col_off = row, col

        window = windows.Window(row_off=row_off, col_off=col_off, width=1, height=1)

        img = read(
            dataset,
            indexes=indexes,
            window=window,
            out_dtype=out_dtype,
            resampling_method=resampling_method,
            unscale=unscale,
            post_process=post_process,
        )

        return PointData(
            img.array[:, 0, 0],
            band_names=img.band_names,
            band_descriptions=img.band_descriptions,
            coordinates=coordinates,
            crs=coord_crs,
            pixel_location=(col, row),
            nodata=img.nodata,
            metadata=img.metadata,
        )
