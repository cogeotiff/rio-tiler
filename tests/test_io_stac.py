"""tests rio_tiler.io.stac"""

import json
import os
import ssl
import sys
from typing import Any, List, Set
from unittest.mock import patch
from urllib.parse import urlparse

import attr
import morecantile
import numpy
import pystac
import pytest
import rasterio
import xarray
from morecantile import TileMatrixSet
from rasterio._env import get_gdal_config
from rasterio.crs import CRS

from rio_tiler.constants import WEB_MERCATOR_TMS
from rio_tiler.errors import InvalidAssetName, MissingAssets, TileOutsideBounds
from rio_tiler.io import BaseReader, Reader, STACReader, XarrayReader
from rio_tiler.io.stac import DEFAULT_VALID_TYPE
from rio_tiler.io.xarray import Options
from rio_tiler.models import BandStatistics
from rio_tiler.types import AssetInfo, AssetType, AssetWithOptions

PREFIX = os.path.join(os.path.dirname(__file__), "fixtures")
STAC_PATH = os.path.join(PREFIX, "stac.json")
STAC_PATH_PROJ = os.path.join(PREFIX, "stac_proj.json")
STAC_PATH_PROJ_2_0 = os.path.join(PREFIX, "stac_proj_2_0.json")
STAC_PATH_PROJ_2_0_ASSETS = os.path.join(PREFIX, "stac_proj_2_0_assets.json")
STAC_REL_PATH = os.path.join(PREFIX, "stac_relative.json")
STAC_GDAL_PATH = os.path.join(PREFIX, "stac_headers.json")
STAC_RASTER_V1_PATH = os.path.join(PREFIX, "stac_raster_v1.json")
STAC_RASTER_PATH = os.path.join(PREFIX, "stac_raster.json")
STAC_WRONGSTATS_PATH = os.path.join(PREFIX, "stac_wrong_stats.json")
STAC_ALTERNATE_PATH = os.path.join(PREFIX, "stac_alternate.json")
STAC_GRIB_PATH = os.path.join(PREFIX, "stac_grib.json")
STAC_NETCDF_PATH = os.path.join(PREFIX, "stac_netcdf.json")
STAC_ROTATED_AFFINE = os.path.join(PREFIX, "stac-proj-titiler-issue1074.json")
STAC_BANDS = os.path.join(PREFIX, "stac_bands.json")
STAC_BANDS_V1 = os.path.join(PREFIX, "stac_bands_v1.json")

with open(STAC_PATH) as f:
    item = json.loads(f.read())


def mock_rasterio_open(asset):
    """Mock rasterio Open."""
    assert asset.startswith("http://somewhere-over-the-rainbow.io")
    asset = asset.replace("http://somewhere-over-the-rainbow.io", PREFIX)
    return rasterio.open(asset)


@patch("rio_tiler.io.stac.aws_get_object")
@patch("rio_tiler.io.stac.httpx")
def test_fetch_stac(httpx, s3_get):
    """Test STACReader."""
    # Local path
    with STACReader(STAC_PATH) as stac:
        assert stac.get_minzoom() == 0
        assert stac.get_maxzoom() == 24
        assert stac.bounds
        assert stac.input == STAC_PATH
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]
    httpx.assert_not_called()
    s3_get.assert_not_called()

    with STACReader(STAC_PATH, tms=morecantile.tms.get("GNOSISGlobalGrid")) as stac:
        assert stac.get_minzoom() == 0
        assert stac.get_maxzoom() == 28
        assert stac.bounds

    with STACReader(STAC_PATH, minzoom=4, maxzoom=8) as stac:
        assert stac.get_minzoom() == 4
        assert stac.get_maxzoom() == 8
        assert stac.bounds

    # Load from dict
    with STACReader(None, item=item) as stac:
        assert stac.get_minzoom() == 0
        assert stac.get_maxzoom() == 24
        assert not stac.input
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]
    httpx.assert_not_called()
    s3_get.assert_not_called()

    # Exclude red
    with STACReader(STAC_PATH, exclude_assets={"red"}) as stac:
        assert stac.assets == ["green", "blue", "lowres", "rgb"]
    httpx.assert_not_called()
    s3_get.assert_not_called()

    # Only include red asset
    with STACReader(STAC_PATH, include_assets={"red"}) as stac:
        assert stac.assets == ["red"]
    httpx.assert_not_called()
    s3_get.assert_not_called()

    # Only include png
    with STACReader(STAC_PATH, include_asset_types={"image/png"}) as stac:
        assert "thumbnail" in stac.assets
    httpx.assert_not_called()
    s3_get.assert_not_called()

    # Include assets/types
    with STACReader(
        STAC_PATH,
        include_assets={"thumbnail", "overview"},
        include_asset_types={"image/png"},
    ) as stac:
        assert stac.assets == ["thumbnail"]
    httpx.assert_not_called()
    s3_get.assert_not_called()

    # No valid assets
    with pytest.raises(MissingAssets):
        with STACReader(STAC_PATH, include_assets={"B1"}) as stac:
            pass
    httpx.assert_not_called()
    s3_get.assert_not_called()

    # HTTP
    class MockResponse:
        def __init__(self, data):
            self.data = data

        def json(self):
            return json.loads(self.data)

        def raise_for_status(self):
            return True

    with open(STAC_PATH, "r") as f:
        httpx.get.return_value = MockResponse(f.read())

    with STACReader("http://somewhereovertherainbow.io/mystac.json") as stac:
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]
    httpx.get.assert_called_once()
    s3_get.assert_not_called()
    httpx.mock_reset()

    # S3
    with open(STAC_PATH, "r") as f:
        s3_get.return_value = f.read()

    with STACReader("s3://somewhereovertherainbow.io/mystac.json") as stac:
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]
    httpx.assert_not_called()
    s3_get.assert_called_once()
    assert s3_get.call_args[0] == ("somewhereovertherainbow.io", "mystac.json")


def test_asset_list_does_not_copy_the_item():
    """The asset list is built from the item's assets in place, not via `get_assets()`."""
    with open(STAC_PATH, "r") as f:
        item = pystac.Item.from_dict(json.load(f))

    def _fail(*args: Any, **kwargs: Any):
        raise AssertionError("the asset list must not copy the item")

    with patch.object(pystac.Item, "get_assets", _fail):
        with STACReader(None, item=item) as stac:
            assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]

    # the assets that were inspected are the item's own, not copies of them
    assert all(item.assets[name].owner is item for name in stac.assets)


@pytest.mark.skipif(sys.version_info < (3, 10), reason="requires python3.9 or higher")
def test_projection_extension():
    """Test STAC with the projection extension."""
    with STACReader(STAC_PATH_PROJ) as stac:
        assert stac.get_minzoom() == 6
        assert stac.get_maxzoom() == 7
        assert stac.bounds
        assert stac.crs == CRS.from_epsg(32617)

    with STACReader(STAC_PATH_PROJ_2_0) as stac:
        assert stac.get_minzoom() == 6
        assert stac.get_maxzoom() == 7
        assert stac.bounds
        assert stac.crs == CRS.from_epsg(32617)

    with STACReader(STAC_PATH_PROJ_2_0_ASSETS) as stac:
        assert stac.get_minzoom() == 6
        assert stac.get_maxzoom() == 7
        assert stac.bounds
        assert stac.crs == CRS.from_epsg(32617)

    with STACReader(STAC_PATH_PROJ, minzoom=4, maxzoom=8) as stac:
        assert stac.get_minzoom() == 4
        assert stac.get_maxzoom() == 8
        assert stac.bounds
        assert stac.crs == CRS.from_epsg(32617)


@patch("rio_tiler.io.rasterio.rasterio")
def test_tile_valid(rio):
    """Should raise or return tiles."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        with pytest.raises(TileOutsideBounds):
            stac.tile(701, 102, 8, assets="green")

        with pytest.raises(InvalidAssetName):
            stac.tile(71, 102, 8, assets="vert")

        # missing asset/expression
        with pytest.raises(MissingAssets):
            stac.tile(71, 102, 8)

        img = stac.tile(71, 102, 8, assets="green")
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green_b1"]

        imge = stac.tile(71, 102, 8, assets={"name": "green", "expression": "b1*2"})
        assert imge.band_descriptions == ["green_b1*2"]
        numpy.array_equal(imge.array, img.array * 2)

        imge = stac.tile(
            71, 102, 8, assets={"name": "green", "expression": "b1*2"}, asset_as_band=True
        )
        # NOTE: We can't keep track of the sub-expression in band description when asset_as_band=True
        assert imge.band_descriptions == ["green"]
        numpy.array_equal(imge.array, img.array * 2)

        img = stac.tile(71, 102, 8, assets=("green",))
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green_b1"]

        img = stac.tile(71, 102, 8, assets="green", asset_as_band=True)
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green"]

        img = stac.tile(71, 102, 8, assets=("green", "red"))
        assert img.data.shape == (2, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1", "b2"]
        assert img.band_descriptions == ["green_b1", "red_b1"]

        img = stac.tile(71, 102, 8, assets=("green", "red"), expression="b1/b2")
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green_b1/red_b1"]

        img = stac.tile(
            71, 102, 8, assets=("green", "red"), expression="b1/b2", asset_as_band=True
        )
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green/red"]

        img = stac.tile(
            71,
            102,
            8,
            assets=(
                {"name": "green", "indexes": [1, 1]},
                {"name": "red", "indexes": [1]},
            ),
        )
        assert img.data.shape == (3, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_names == ["b1", "b2", "b3"]
        assert img.band_descriptions == ["green_b1", "green_b1", "red_b1"]

        img = stac.tile(
            71,
            102,
            8,
            assets=(
                {"name": "green", "indexes": [1]},
                {"name": "red", "indexes": [1]},
            ),
            expression="b1*2;b1;b2*2",
        )
        assert img.data.shape == (3, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_descriptions == ["green_b1*2", "green_b1", "red_b1*2"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_part_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    bbox = (-80.477, 32.7988, -79.737, 33.4453)

    with STACReader(STAC_PATH) as stac:
        with pytest.raises(InvalidAssetName):
            stac.part(bbox, assets="vert")

        # missing asset/expression
        with pytest.raises(MissingAssets):
            stac.part(bbox)

        img = stac.part(bbox, assets="green")
        assert img.data.shape == (1, 73, 83)
        assert img.mask.shape == (73, 83)
        assert img.band_descriptions == ["green_b1"]

        img = stac.part(bbox, assets="green", asset_as_band=True)
        assert img.data.shape == (1, 73, 83)
        assert img.mask.shape == (73, 83)
        assert img.band_descriptions == ["green"]

        img = stac.part(bbox, assets=("green",))
        assert img.data.shape == (1, 73, 83)
        assert img.mask.shape == (73, 83)

        img = stac.part(bbox, assets=["green", "red"], expression="b1/b2")
        assert img.data.shape == (1, 73, 83)
        assert img.mask.shape == (73, 83)
        assert img.band_descriptions == ["green_b1/red_b1"]

        img = stac.part(
            bbox, assets=["green", "red"], expression="b1/b2", asset_as_band=True
        )
        assert img.data.shape == (1, 73, 83)
        assert img.mask.shape == (73, 83)
        assert img.band_descriptions == ["green/red"]

        img = stac.part(bbox, assets="green", max_size=30)
        assert img.data.shape == (1, 27, 30)
        assert img.mask.shape == (27, 30)
        assert img.band_descriptions == ["green_b1"]

        img = stac.part(
            bbox,
            assets=(
                {"name": "green", "indexes": [1, 1]},
                {"name": "red", "indexes": [1]},
            ),
        )
        assert img.data.shape == (3, 73, 83)
        assert img.mask.shape == (73, 83)
        assert img.band_descriptions == ["green_b1", "green_b1", "red_b1"]

        img = stac.part(
            bbox,
            assets=(
                {"name": "green", "indexes": [1]},
                {"name": "red", "indexes": [1]},
            ),
            expression="b1*2;b1;b2*2",
        )
        assert img.data.shape == (3, 73, 83)
        assert img.mask.shape == (73, 83)
        assert img.band_descriptions == ["green_b1*2", "green_b1", "red_b1*2"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_preview_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        with pytest.raises(InvalidAssetName):
            stac.preview(assets="vert")

        # missing asset/expression
        with pytest.raises(MissingAssets):
            stac.preview()

        img = stac.preview(assets="green")
        assert img.data.shape == (1, 259, 255)
        assert img.mask.shape == (259, 255)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green_b1"]

        img = stac.preview(assets="green", asset_as_band=True)
        assert img.data.shape == (1, 259, 255)
        assert img.mask.shape == (259, 255)
        assert img.band_names == ["b1"]
        assert img.band_descriptions == ["green"]

        img = stac.preview(assets=("green",))
        assert img.data.shape == (1, 259, 255)
        assert img.mask.shape == (259, 255)

        img = stac.preview(assets=("green", "red"), expression="b1/b2")
        assert img.data.shape == (1, 259, 255)
        assert img.mask.shape == (259, 255)
        assert img.band_descriptions == ["green_b1/red_b1"]

        img = stac.preview(
            assets=("green", "red"), expression="b1/b2", asset_as_band=True
        )
        assert img.data.shape == (1, 259, 255)
        assert img.mask.shape == (259, 255)
        assert img.band_descriptions == ["green/red"]

        img = stac.preview(
            assets=(
                {"name": "green", "indexes": [1, 1]},
                {"name": "red", "indexes": [1]},
            ),
        )
        assert img.data.shape == (3, 259, 255)
        assert img.mask.shape == (259, 255)
        assert img.band_descriptions == ["green_b1", "green_b1", "red_b1"]

        img = stac.preview(
            assets=(
                {"name": "green", "indexes": [1]},
                {"name": "red", "indexes": [1]},
            ),
            expression="b1*2;b1;b2*2",
        )
        assert img.data.shape == (3, 259, 255)
        assert img.mask.shape == (259, 255)
        assert img.band_descriptions == ["green_b1*2", "green_b1", "red_b1*2"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_point_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        with pytest.raises(InvalidAssetName):
            stac.point(-80.477, 33.4453, assets="vert")

        # missing asset/expression
        with pytest.raises(MissingAssets):
            stac.point(-80.477, 33.4453)

        pt = stac.point(-80.477, 33.4453, assets="green")
        assert len(pt.data) == 1
        assert pt.band_descriptions == ["green_b1"]

        pt = stac.point(-80.477, 33.4453, assets="green", asset_as_band=True)
        assert len(pt.data) == 1
        assert pt.band_descriptions == ["green"]

        pt = stac.point(-80.477, 33.4453, assets=("green",))
        assert len(pt.data) == 1
        assert pt.band_descriptions == ["green_b1"]

        pt = stac.point(-80.477, 33.4453, assets=("green", "red"))
        assert len(pt.data) == 2
        assert numpy.array_equal(pt.data, numpy.array([7994, 7003]))
        assert pt.band_descriptions == ["green_b1", "red_b1"]

        pt = stac.point(-80.477, 33.4453, assets=("green", "red"), expression="b1/b2")
        assert len(pt.data) == 1
        assert numpy.array_equal(pt.data, numpy.array([7994 / 7003]))
        assert pt.band_descriptions == ["green_b1/red_b1"]

        pt = stac.point(
            -80.477,
            33.4453,
            assets=("green", "red"),
            expression="b1/b2",
            asset_as_band=True,
        )
        assert pt.band_descriptions == ["green/red"]

        pt = stac.point(
            -80.477,
            33.4453,
            assets=(
                {"name": "green", "indexes": [1, 1]},
                {"name": "red", "indexes": [1]},
            ),
        )
        assert len(pt.data) == 3
        assert len(pt.mask) == 1
        assert numpy.array_equal(pt.data, numpy.array([7994, 7994, 7003]))
        assert pt.band_descriptions == ["green_b1", "green_b1", "red_b1"]

        pt = stac.point(
            -80.477,
            33.4453,
            assets=(
                {"name": "green", "indexes": [1]},
                {"name": "red", "indexes": [1]},
            ),
            expression="b1*2;b1;b2*2",
        )
        assert len(pt.data) == 3
        assert len(pt.mask) == 1
        assert pt.band_descriptions == ["green_b1*2", "green_b1", "red_b1*2"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_statistics_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        with pytest.warns(UserWarning):
            stats = stac.statistics()
            assert stats["red"]
            assert stats["green"]
            assert stats["blue"]

        with pytest.raises(InvalidAssetName):
            stac.statistics(assets="vert")

        stats = stac.statistics(assets="green")
        assert stats["green"]
        assert isinstance(stats["green"]["b1"], BandStatistics)
        assert stats["green"]["b1"].description == "b1"

        stats = stac.statistics(assets=("green", "red"), hist_options={"bins": 20})
        assert len(stats) == 2
        assert len(stats["green"]["b1"].histogram[0]) == 20

        # Check that asset_expression is passed
        stats = stac.statistics(
            assets=(
                {"name": "green", "expression": "b1*2"},
                {"name": "red", "expression": "b1+100"},
            ),
        )
        assert stats["green|expression=b1*2"]
        assert isinstance(stats["green|expression=b1*2"]["b1"], BandStatistics)
        assert stats["green|expression=b1*2"]["b1"].description == "b1*2"
        assert isinstance(stats["red|expression=b1+100"]["b1"], BandStatistics)
        assert stats["red|expression=b1+100"]["b1"].description == "b1+100"

        stats = stac.statistics(
            assets=(
                {"name": "green", "indexes": 1},
                {"name": "red", "indexes": 1},
            ),
        )
        assert stats["green|indexes=1"]
        assert isinstance(stats["green|indexes=1"]["b1"], BandStatistics)
        assert isinstance(stats["red|indexes=1"]["b1"], BandStatistics)

        stats = stac.statistics(
            assets={"name": "green", "indexes": [1]},
        )
        assert stats["green|indexes=[1]"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_merged_statistics_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        with pytest.warns(UserWarning):
            stats = stac.merged_statistics()
            assert len(stats) == 7
            assert isinstance(stats["b1"], BandStatistics)
            assert stats["b1"].description == "red_b1"
            assert stats["b2"].description == "green_b1"
            assert stats["b3"].description == "blue_b1"
            assert stats["b5"].description == "rgb_b1"
            assert stats["b6"].description == "rgb_b2"
            assert stats["b7"].description == "rgb_b3"

        with pytest.warns(UserWarning):
            stats = stac.merged_statistics(expression="b1+b5")
            assert len(stats) == 1
            assert isinstance(stats["b1"], BandStatistics)
            assert stats["b1"].description == "red_b1+rgb_b1"

        with pytest.raises(InvalidAssetName):
            stac.merged_statistics(assets="vert")

        stats = stac.merged_statistics(assets="green")
        assert isinstance(stats["b1"], BandStatistics)
        assert stats["b1"].description == "green_b1"

        stats = stac.merged_statistics(assets=("green", "red"), hist_options={"bins": 20})
        assert len(stats) == 2
        assert len(stats["b1"].histogram[0]) == 20
        assert len(stats["b2"].histogram[0]) == 20

        stats = stac.merged_statistics(
            assets=("green", "red"),
            expression="b1*2;b1;b2+100",
        )
        assert isinstance(stats["b1"], BandStatistics)
        assert stats["b1"].description == "green_b1*2"
        assert stats["b3"].description == "red_b1+100"

        stats = stac.merged_statistics(
            assets=("green", "red"),
            expression="b1*2;b1;b2+100",
            asset_as_band=True,
        )
        assert isinstance(stats["b1"], BandStatistics)
        assert stats["b1"].description == "green*2"
        assert stats["b3"].description == "red+100"


@patch("rio_tiler.io.rasterio.rasterio")
def test_info_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        with pytest.raises(InvalidAssetName):
            stac.info(assets="vert")

        with pytest.warns(UserWarning):
            meta = stac.info()
            assert meta["red"]
            assert meta["green"]
            assert meta["blue"]

        meta = stac.info(assets="green")
        assert meta["green"]

        meta = stac.info(assets=("green", "red"))
        assert meta["green"]
        assert meta["red"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_feature_valid(rio):
    """Should raise or return data."""
    rio.open = mock_rasterio_open

    feat = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [-80.013427734375, 33.03169299978312],
                    [-80.3045654296875, 32.588477769459146],
                    [-80.05462646484375, 32.42865847084369],
                    [-79.45037841796875, 32.6093028087336],
                    [-79.47235107421875, 33.43602551072033],
                    [-79.89532470703125, 33.47956309444182],
                    [-80.1068115234375, 33.37870592138779],
                    [-80.30181884765625, 33.27084277265288],
                    [-80.0628662109375, 33.146750228776455],
                    [-80.013427734375, 33.03169299978312],
                ]
            ],
        },
    }

    with STACReader(STAC_PATH) as stac:
        with pytest.raises(InvalidAssetName):
            stac.feature(feat, assets="vert")

        # missing asset/expression
        with pytest.raises(MissingAssets):
            stac.feature(feat)

        img = stac.feature(feat, assets="green")
        assert img.data.shape == (1, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["green_b1"]

        img = stac.feature(feat, assets="green", asset_as_band=True)
        assert img.data.shape == (1, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["green"]

        img = stac.feature(feat, assets=("green",))
        assert img.data.shape == (1, 118, 96)
        assert img.mask.shape == (118, 96)

        img = stac.feature(feat, assets=["green", "red"], expression="b1/b2")
        assert img.data.shape == (1, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["green_b1/red_b1"]

        img = stac.feature(
            feat, assets=["green", "red"], expression="b1/b2", asset_as_band=True
        )
        assert img.band_descriptions == ["green/red"]

        img = stac.feature(feat, assets="green", max_size=30)
        assert img.data.shape == (1, 30, 25)
        assert img.mask.shape == (30, 25)

        img = stac.feature(
            feat,
            assets=(
                {"name": "green", "indexes": [1, 1]},
                {"name": "red", "indexes": [1]},
            ),
        )
        assert img.data.shape == (3, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["green_b1", "green_b1", "red_b1"]

        img = stac.feature(
            feat,
            assets=(
                {"name": "green", "indexes": [1]},
                {"name": "red", "indexes": [1]},
            ),
            expression="b1*2;b1;b2*2",
        )
        assert img.data.shape == (3, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["green_b1*2", "green_b1", "red_b1*2"]

        img = stac.feature(
            feat,
            assets=(
                {"name": "green", "indexes": [1]},
                {"name": "red", "indexes": [1]},
            ),
            expression="b1*2;b1;b2*2",
            asset_as_band=True,
        )
        assert img.data.shape == (3, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["green*2", "green", "red*2"]

        # NOTE: This tests fails every odd time. There is something weird happening with catch_warnings
        # with pytest.warns(
        #     UserWarning,
        #     match="Cannot concatenate images with different size. Will resize using max width/heigh",
        # ):
        img = stac.feature(feat, assets=("blue", "lowres"))
        assert img.data.shape == (2, 118, 96)
        assert img.mask.shape == (118, 96)
        assert img.band_descriptions == ["blue_b1", "lowres_b1"]


def test_relative_assets():
    """Should return absolute href for assets"""
    with STACReader(STAC_REL_PATH) as stac:
        for _key, asset in stac.item.assets.items():
            assert asset.get_absolute_href().startswith(PREFIX)
        assert len(stac.assets) == 5

        for asset in stac.assets:
            assert stac._get_asset_info(asset)["url"].startswith(PREFIX)


@patch("rio_tiler.io.stac.httpx")
def test_fetch_stac_non_json_options(httpx):
    """test non-JSON serializable options forwarding."""

    class MockResponse:
        def __init__(self, data):
            self.data = data

        def json(self):
            return json.loads(self.data)

        def raise_for_status(self):
            return True

    with open(STAC_PATH, "r") as f:
        httpx.get.return_value = MockResponse(f.read())

    ctx = ssl.create_default_context()
    for _ in range(2):
        with STACReader(
            "http://somewhereovertherainbow.io/mystac-ssl.json",
            fetch_options={"verify": ctx},
        ) as stac:
            assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]

    httpx.get.assert_called_once()
    assert httpx.get.call_args[1]["verify"] is ctx


@patch("rio_tiler.io.stac.aws_get_object")
@patch("rio_tiler.io.stac.httpx")
def test_fetch_stac_client_options(httpx, s3_get):
    """test options forwarding."""

    # HTTP
    class MockResponse:
        def __init__(self, data):
            self.data = data

        def json(self):
            return json.loads(self.data)

        def raise_for_status(self):
            return True

    with open(STAC_PATH, "r") as f:
        httpx.get.return_value = MockResponse(f.read())

    with STACReader(
        "http://somewhereovertherainbow.io/mystac.json",
        fetch_options={
            "auth": ("user", "pass"),
            "headers": {"Authorization": "Bearer token"},
        },
    ) as stac:
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]
    httpx.get.assert_called_once()
    assert httpx.get.call_args[1]["auth"] == ("user", "pass")
    assert httpx.get.call_args[1]["headers"] == {"Authorization": "Bearer token"}
    s3_get.assert_not_called()

    with STACReader(
        "http://somewhereovertherainbow.io/mystac.json",
        fetch_options={
            "auth": ("user", "pass"),
            "headers": {"Authorization": "Bearer token"},
        },
    ) as stac:
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]

    # Check if it was cached
    assert httpx.get.call_count == 1
    s3_get.assert_not_called()

    # S3
    with open(STAC_PATH, "r") as f:
        s3_get.return_value = f.read()

    with STACReader(
        "s3://somewhereovertherainbow.io/mystac.json",
        fetch_options={"request_pays": True},
    ) as stac:
        assert stac.assets == ["red", "green", "blue", "lowres", "rgb"]
    httpx.assert_not_called()
    s3_get.assert_called_once()
    assert s3_get.call_args[1]["request_pays"]
    assert s3_get.call_args[0] == ("somewhereovertherainbow.io", "mystac.json")


@patch("rio_tiler.io.rasterio.rasterio")
def test_img_dataset_stats(rio):
    """Make sure dataset statistics are forwarded."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_PATH) as stac:
        img = stac.preview(assets=("green", "red"))
        assert img.dataset_statistics == [(6883, 62785), (6101, 65035)]

        img = stac.preview(
            assets=[{"name": "green"}, {"name": "red"}],
        )
        assert img.dataset_statistics == [(6883, 62785), (6101, 65035)]

        img = stac.preview(
            assets=[{"name": "green", "indexes": [1, 1, 1]}, {"name": "red"}],
        )
        assert img.dataset_statistics == [
            (6883, 62785),
            (6883, 62785),
            (6883, 62785),
            (6101, 65035),
        ]

        img = stac.preview(
            assets=[{"name": "green", "expression": "b1"}, {"name": "red"}],
        )
        assert img.dataset_statistics == [
            (6883.0, 62785.0),
            (6101.0, 65035.0),
        ]

        img = stac.preview(assets=["green", "red"], expression="b1/b2")
        assert img.dataset_statistics == [(6883 / 65035, 62785 / 6101)]


@attr.s
class CustomReader(Reader):
    """Custom Reader for STAC."""

    def __attrs_post_init__(self):
        """Post Init."""
        assert get_gdal_config("GDAL_INGESTED_BYTES_AT_OPEN") == 50000
        super().__attrs_post_init__()


@patch("rio_tiler.io.rasterio.rasterio")
def test_gdal_env_setting(rio):
    """Test Env settings."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_GDAL_PATH, reader=CustomReader) as stac:
        assert not get_gdal_config("GDAL_INGESTED_BYTES_AT_OPEN") == 50000
        assert stac.preview(assets=["red", "green", "blue"])


@patch("rio_tiler.io.rasterio.rasterio")
def test_metadata_from_stac(rio):
    """Make sure dataset statistics are forwarded from the raster extension."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_RASTER_V1_PATH) as stac:
        info = stac._get_asset_info("green")
        assert info["dataset_statistics"] == [(6883, 62785)]
        assert info["metadata"]
        assert "raster:bands" in info["metadata"]

        img = stac.preview(assets=("green", "red"))
        assert img.dataset_statistics == [(6883, 62785), (6101, 65035)]
        assert img.metadata["red"]["raster:bands"]
        assert img.metadata["green"]

        img = stac.preview(assets=[{"name": "green", "indexes": [1, 1]}])
        assert img.dataset_statistics == [(6883, 62785), (6883, 62785)]

        img = stac.preview(assets=["green", "red"], expression="b1/b2")
        assert img.dataset_statistics == [(6883 / 65035, 62785 / 6101)]
        assert img.metadata["red"]["raster:bands"]
        assert img.metadata["green"]

    with STACReader(STAC_RASTER_PATH) as stac:
        info = stac._get_asset_info("green")
        assert info["dataset_statistics"] == [(6883, 62785)]
        assert info["metadata"]
        assert "bands" in info["metadata"]

        img = stac.preview(assets=("green", "red"))
        assert img.dataset_statistics == [(6883, 62785), (6101, 65035)]

        img = stac.preview(assets=[{"name": "green", "indexes": [1, 1]}])
        assert img.dataset_statistics == [(6883, 62785), (6883, 62785)]

        img = stac.preview(assets=[{"name": "green", "bands": ["green"]}])
        assert img.dataset_statistics == [(6883, 62785)]


@patch("rio_tiler.io.rasterio.rasterio")
def test_expression_with_wrong_stac_stats(rio):
    """Should raise or return tiles."""
    rio.open = mock_rasterio_open

    with STACReader(STAC_WRONGSTATS_PATH) as stac:
        img = stac.tile(451, 76, 9, assets="goodstat")
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_descriptions == ["goodstat_b1"]

        img = stac.tile(
            451,
            76,
            9,
            assets="goodstat",
            expression="where((b1>0.5),1,0)",
            asset_as_band=True,
        )
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_descriptions == ["where((goodstat>0.5),1,0)"]

        img = stac.tile(451, 76, 9, assets=("wrongstat",))
        assert img.data.shape == (1, 256, 256)
        assert img.mask.shape == (256, 256)
        assert img.band_descriptions == ["wrongstat_b1"]

        asset_info = stac._get_asset_info("wrongstat")
        url = asset_info["url"]
        with stac.reader(url, tms=stac.tms, **stac.reader_options) as src:
            img = src.tile(451, 76, 9, expression="where((b1>0.5),1,0)")
            assert img.data.shape == (1, 256, 256)
            assert img.mask.shape == (256, 256)
            assert img.band_descriptions == ["where((b1>0.5),1,0)"]


@patch("rio_tiler.io.rasterio.rasterio")
def test_default_assets(rio):
    """Should raise or return tiles."""
    rio.open = mock_rasterio_open

    bbox = (-80.477, 32.7988, -79.737, 33.4453)

    feat = {
        "type": "Feature",
        "properties": {},
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [-80.013427734375, 33.03169299978312],
                    [-80.3045654296875, 32.588477769459146],
                    [-80.05462646484375, 32.42865847084369],
                    [-79.45037841796875, 32.6093028087336],
                    [-79.47235107421875, 33.43602551072033],
                    [-79.89532470703125, 33.47956309444182],
                    [-80.1068115234375, 33.37870592138779],
                    [-80.30181884765625, 33.27084277265288],
                    [-80.0628662109375, 33.146750228776455],
                    [-80.013427734375, 33.03169299978312],
                ]
            ],
        },
    }

    with STACReader(STAC_PATH, default_assets=["green"]) as stac:
        with pytest.warns(UserWarning):
            img = stac.tile(71, 102, 8)
            assert img.data.shape == (1, 256, 256)
            assert img.mask.shape == (256, 256)
            assert img.band_descriptions == ["green_b1"]

        with pytest.warns(UserWarning):
            pt = stac.point(-80.477, 33.4453)
            assert len(pt.data) == 1
            assert pt.band_descriptions == ["green_b1"]

        with pytest.warns(UserWarning):
            img = stac.preview()
            assert img.data.shape == (1, 259, 255)
            assert img.mask.shape == (259, 255)
            assert img.band_descriptions == ["green_b1"]

        with pytest.warns(UserWarning):
            img = stac.part(bbox)
            assert img.data.shape == (1, 73, 83)
            assert img.mask.shape == (73, 83)
            assert img.band_descriptions == ["green_b1"]

        with pytest.warns(UserWarning):
            img = stac.feature(feat)
            assert img.data.shape == (1, 118, 96)
            assert img.mask.shape == (118, 96)
            assert img.band_descriptions == ["green_b1"]


def test_netcdf_reader():  # noqa: C901
    """Should use the correct reader depending on the media type."""

    @attr.s
    class NetCDFReader(XarrayReader):
        """Reader: Open NetCDF file and access DataArray."""

        src_path: str = attr.ib()
        variable: str = attr.ib()

        tms: TileMatrixSet = attr.ib(default=WEB_MERCATOR_TMS)

        ds: xarray.Dataset = attr.ib(init=False)
        input: xarray.DataArray = attr.ib(init=False)

        options: Options = attr.ib()

        _dims: List = attr.ib(init=False, factory=list)

        @options.default
        def _options_default(self):
            return {}

        def __attrs_post_init__(self):
            """Set bounds and CRS."""
            self.ds = xarray.open_dataset(self.src_path, decode_coords="all")
            da = self.ds[self.variable]

            # Make sure we have a valid CRS
            crs = da.rio.crs or "epsg:4326"
            da = da.rio.write_crs(crs)

            if "time" in da.dims:
                da = da.isel(time=0)

            self.input = da

            super().__attrs_post_init__()

    valid_types = {
        "image/tiff; application=geotiff",
        "application/x-netcdf",
    }

    @attr.s
    class CustomSTACReader(STACReader):
        include_asset_types: Set[str] = attr.ib(default=valid_types)

        def _get_reader(self, asset_info: AssetInfo) -> type[BaseReader]:
            """Get Asset Reader."""
            asset_type = asset_info.get("media_type", None)
            if asset_type and asset_type in [
                "application/x-netcdf",
            ]:
                return NetCDFReader

            return Reader

        def _get_options(
            self,
            asset: AssetWithOptions,
            metadata: pystac.Asset,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            method_options: dict[str, Any] = {}
            reader_options: dict[str, Any] = {}

            # Indexes
            if indexes := asset.get("indexes"):
                method_options["indexes"] = indexes
            # Expression
            if expr := asset.get("expression"):
                method_options["expression"] = expr
            # Variable
            if variable := asset.get("variable"):
                reader_options["variable"] = variable
            # Bands
            if bands := asset.get("bands", []):
                stac_bands = metadata.extra_fields.get(
                    "bands"
                ) or metadata.extra_fields.get("eo:bands")
                if not stac_bands:
                    raise ValueError(
                        "Asset does not have 'bands' metadata, unable to use 'bands' option"
                    )

                if metadata.media_type == "application/x-netcdf":
                    common_to_variable = {
                        b.get("eo:common_name") or b.get("common_name") or b["name"]: b[
                            "name"
                        ]
                        for b in stac_bands
                    }
                    method_options["variables"] = [
                        common_to_variable.get(v, v) for v in bands
                    ]
                else:
                    common_to_variable = {
                        b.get("eo:common_name")
                        or b.get("common_name")
                        or b.get("name")
                        or ix: ix
                        for ix, b in enumerate(stac_bands, 1)
                    }
                    band_indexes: list[int] = []
                    for b in bands:
                        if idx := common_to_variable.get(b):
                            band_indexes.append(idx)
                        else:
                            raise ValueError(
                                f"Band '{b}' not found in asset metadata, unable to use 'bands' option"
                            )

                        method_options["indexes"] = band_indexes

            return reader_options, method_options

    with CustomSTACReader(STAC_NETCDF_PATH) as stac:
        assert stac.assets == ["geotiff", "netcdf"]
        info = stac._get_asset_info("netcdf")
        assert info["media_type"] == "application/x-netcdf"
        assert stac._get_reader(info) == NetCDFReader

        info = stac._get_asset_info("geotiff")
        assert info["media_type"] == "image/tiff; application=geotiff"
        assert stac._get_reader(info) == Reader

    # Pass reader options in object init
    with CustomSTACReader(
        STAC_NETCDF_PATH, reader_options={"variable": "dataset"}
    ) as stac:
        info = stac.info(assets=["netcdf"])
        assert info["netcdf"].crs

        img = stac.preview(assets=["netcdf"])
        assert img.band_descriptions == ["netcdf_dataset"]

    # Pass reader options in asset input
    with CustomSTACReader(STAC_NETCDF_PATH) as stac:
        info = stac.info(assets=[{"name": "netcdf", "variable": "dataset"}])
        assert info["netcdf|variable=dataset"].crs

        img = stac.preview(assets=[{"name": "netcdf", "variable": "dataset"}])
        assert img.band_descriptions == ["netcdf_dataset"]


@patch("rio_tiler.io.stac.STAC_ALTERNATE_KEY", "s3")
def test_alternate_assets():
    """Should return the alternate key"""
    with STACReader(STAC_ALTERNATE_PATH) as stac:
        assert stac._get_asset_info("red")["url"].startswith("s3://")
        # fall back to href when alternate doesn't exist
        assert stac._get_asset_info("blue")["url"].startswith("http://")


def test_vrt_string_assets():
    """Should work with VRT connection string"""
    VALID_TYPE = {
        *DEFAULT_VALID_TYPE,
        "application/wmo-GRIB2",
    }

    @attr.s
    class CustomSTACReader(STACReader):
        def _parse_vrt_asset(self, asset: str) -> tuple[str, str | None]:
            if asset.startswith("vrt://") and asset not in self.assets:
                parsed = urlparse(asset)
                if not parsed.netloc:
                    raise InvalidAssetName(
                        f"'{asset}' is not valid, couldn't find valid asset"
                    )

                if parsed.netloc not in self.assets:
                    raise InvalidAssetName(
                        f"'{parsed.netloc}' is not valid, should be one of {self.assets}"
                    )

                return parsed.netloc, parsed.query

            return asset, None

        def _get_asset_info(self, asset: AssetType) -> AssetInfo:  # noqa: C901
            """Validate asset names and return asset's info.

            Args:
                asset (AssetType): STAC asset name.

            Returns:
                AssetInfo: STAC asset info.

            """
            asset_name: str
            if isinstance(asset, dict):
                if not asset.get("name"):
                    raise ValueError("asset dictionary does not have `name` key")

                asset_name, vrt_options = self._parse_vrt_asset(asset["name"])
                asset["name"] = asset_name
                info = super()._get_asset_info(asset)

                if vrt_options:
                    info["url"] = f"vrt://{info['url']}?{vrt_options}"

            else:
                asset_name, vrt_options = self._parse_vrt_asset(asset)
                info = super()._get_asset_info(asset_name)
                if vrt_options:
                    info["url"] = f"vrt://{info['url']}?{vrt_options}"

            return info

    with CustomSTACReader(STAC_GRIB_PATH, include_asset_types=VALID_TYPE) as stac:
        assert stac.assets == ["asset"]
        info = stac._get_asset_info("asset")
        assert info["url"]

        info_vrt = stac._get_asset_info("vrt://asset")
        # without any option there is no need to use the vrt prefix
        assert info["url"] == info_vrt["url"]

        info_vrt = stac._get_asset_info("vrt://asset?bands=1")
        assert not info["url"] == info_vrt["url"]
        assert info_vrt["url"].startswith("vrt://") and info_vrt["url"].endswith(
            "?bands=1"
        )

        with pytest.raises(InvalidAssetName):
            stac._get_asset_info("vrt://somthing?bands=1")

        with pytest.raises(InvalidAssetName):
            stac._get_asset_info("vrt://?bands=1")

        info = stac.info(assets="vrt://asset?bands=1")
        assert info["vrt://asset?bands=1"]
        assert len(info["vrt://asset?bands=1"].band_metadata) == 1

        info = stac.info(assets="vrt://asset?bands=1,2")
        assert info["vrt://asset?bands=1,2"]
        assert len(info["vrt://asset?bands=1,2"].band_metadata) == 2

        img = stac.preview(assets="vrt://asset?bands=1")
        assert img.array.shape[0] == 1


def test_stac_with_rotate_affine():
    """Make sure we can handle rotated transform in proj"""
    with STACReader(STAC_ROTATED_AFFINE) as stac:
        assert stac.transform
        assert stac.bounds
        assert stac.get_geographic_bounds("epsg:4326")


@pytest.mark.parametrize(
    "stac_path",
    [
        STAC_BANDS,
        STAC_BANDS_V1,
    ],
)
def test_stac_with_bands_metadata(stac_path):
    """Select band indexes with band options"""
    with STACReader(stac_path) as stac:
        info = stac._get_asset_info(
            {"name": "rgb_name", "bands": ["band1", "band3"]},
        )
        assert info["method_options"]["indexes"] == [1, 3]

        info = stac._get_asset_info(
            {"name": "rgb_common", "bands": ["blue"]},
        )
        assert info["method_options"]["indexes"] == [3]

        info = stac._get_asset_info(
            {"name": "rgb", "bands": ["blue", "red"]},
        )
        assert info["method_options"]["indexes"] == [3, 1]

        info = stac._get_asset_info(
            {"name": "rgb_indexes", "bands": [1, 2]},
        )
        assert info["method_options"]["indexes"] == [1, 2]


@patch("rio_tiler.io.rasterio.rasterio")
def test_zooms(rio):
    """Test STAC Get minzoom and maxzoom"""
    rio.open = mock_rasterio_open

    with STACReader(input=STAC_PATH) as stac:
        assert stac.get_minzoom() == 0
        assert stac.get_maxzoom() == 24

        assert stac.get_minzoom(assets="red") == 6
        assert stac.get_maxzoom(assets="red") == 7

    with STACReader(input=STAC_PATH, minzoom=9, maxzoom=10) as stac:
        assert stac.get_minzoom() == 9
        assert stac.get_maxzoom() == 10

        assert stac.get_minzoom(assets="red") == 6
        assert stac.get_maxzoom(assets="red") == 7
