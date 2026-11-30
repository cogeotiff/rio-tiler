"""rio-tiler.io"""

from .base import (
    AsyncBaseReader,
    AsyncMultiBaseReader,
    BaseReader,
    MultiBaseReader,
)
from .rasterio import ImageReader, Reader
from .stac import AsyncSTACReader, STACReader
from .xarray import XarrayReader

# Keep Compatibility with <4.0
COGReader = Reader

__all__ = [
    "AsyncBaseReader",
    "AsyncMultiBaseReader",
    "BaseReader",
    "MultiBaseReader",
    "ImageReader",
    "Reader",
    "STACReader",
    "AsyncSTACReader",
    "XarrayReader",
    "COGReader",
]
