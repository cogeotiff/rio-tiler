"""Test rio_tiler.models."""

import warnings
from io import BytesIO

import attr
import numpy
import pytest
import rasterio
from rasterio.crs import CRS
from rasterio.errors import NotGeoreferencedWarning
from rasterio.io import MemoryFile

from rio_tiler.errors import (
    InvalidDatatypeWarning,
    InvalidFormat,
    InvalidPointDataError,
    MaxArraySizeError,
)
from rio_tiler.models import ImageData, PointData


def test_imageData_AutoRescaling():
    """Test ImageData auto rescaling."""
    with pytest.warns(InvalidDatatypeWarning) as w:
        ImageData(numpy.zeros((1, 256, 256), dtype="float32")).render(img_format="PNG")
        assert len(w.list) == 1

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ImageData(numpy.zeros((1, 256, 256), dtype="uint8")).render(img_format="PNG")

    with pytest.warns(InvalidDatatypeWarning) as w:
        ImageData(numpy.zeros((1, 256, 256), dtype="int8")).render(img_format="PNG")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        ImageData(numpy.zeros((1, 256, 256), dtype="uint16")).render(img_format="GTiff")

    with pytest.warns(InvalidDatatypeWarning) as w:
        ImageData(numpy.zeros((1, 256, 256), dtype="uint16")).render(img_format="jpeg")

    with pytest.warns(InvalidDatatypeWarning) as w:
        ImageData(numpy.zeros((3, 256, 256), dtype="uint16")).render(img_format="WEBP")

    with pytest.warns(InvalidDatatypeWarning) as w:
        ImageData(numpy.zeros((3, 256, 256), dtype="int8")).render(
            img_format="JP2OpenJPEG"
        )

    # Make sure that we do not rescale uint16 data when there is a colormap
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        cm = {1: (0, 0, 0, 255), 1000: (255, 255, 255, 255)}
        ImageData(numpy.zeros((1, 256, 256), dtype="uint16")).render(
            img_format="JPEG", colormap=cm
        )


def test_render_does_not_mutate_array():
    """ImageData.render must not mutate the source array (uint8 or float)."""
    data_u8 = numpy.arange(64, dtype="uint8").reshape(1, 8, 8).copy()
    im = ImageData(data_u8.copy())
    before = im.array.copy()
    out = im.render(img_format="PNG")
    assert out
    numpy.testing.assert_array_equal(im.array, before)
    assert im.array.dtype == before.dtype

    data_f = numpy.full((1, 8, 8), 0.5, dtype="float32")
    im = ImageData(data_f.copy())
    before = im.array.copy()
    with pytest.warns(InvalidDatatypeWarning):
        out = im.render(img_format="PNG")
    assert out
    numpy.testing.assert_array_equal(im.array, before)
    assert im.array.dtype == numpy.dtype("float32")


def test_render_add_mask_false_uint8_png():
    """add_mask=False omits alpha band for uint8 PNG."""
    data = numpy.zeros((1, 16, 16), dtype="uint8") + 5
    mask = numpy.zeros((1, 16, 16), dtype="bool")
    mask[0, :4, :4] = True
    im = ImageData(numpy.ma.MaskedArray(data, mask=mask))

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            category=NotGeoreferencedWarning,
            module="rasterio",
        )
        with MemoryFile(im.render(img_format="PNG", add_mask=True)) as mem:
            with mem.open() as src:
                assert src.count == 2
        with MemoryFile(im.render(img_format="PNG", add_mask=False)) as mem:
            with mem.open() as src:
                assert src.count == 1
                assert src.read(1)[0, 0] == 5


@pytest.mark.parametrize(
    "img_format,dtype,add_mask",
    [
        ("PNG", "uint8", True),
        ("PNG", "uint8", False),
        ("JPEG", "uint8", True),
        ("JPEG", "uint8", False),
        ("WEBP", "uint8", True),
        ("WEBP", "uint8", False),
        ("GTIFF", "uint8", True),
        ("NPY", "uint8", True),
        ("NPZ", "uint8", True),
        ("PNG", "float32", True),
        ("PNG", "float32", False),
        ("JPEG", "int16", True),
        ("PNG", "int8", False),
    ],
)
def test_render_does_not_mutate_across_formats(img_format, dtype, add_mask):
    """Skipping the always-copy must not mutate caller data for common drivers."""
    if dtype.startswith("float"):
        data = numpy.full((1, 16, 16), 0.5, dtype=dtype)
    else:
        data = numpy.arange(16 * 16, dtype=dtype).reshape(1, 16, 16)
    mask = numpy.zeros((1, 16, 16), dtype=bool)
    mask[0, :2, :2] = True
    im = ImageData(numpy.ma.MaskedArray(data.copy(), mask=mask.copy()))
    before_data = im.array.data.copy()
    before_mask = im.array.mask.copy()
    before_dtype = im.array.dtype

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", InvalidDatatypeWarning)
        out = im.render(img_format=img_format, add_mask=add_mask)

    assert out
    numpy.testing.assert_array_equal(im.array.data, before_data)
    numpy.testing.assert_array_equal(im.array.mask, before_mask)
    assert im.array.dtype == before_dtype


def test_render_does_not_mutate_alpha_mask():
    """self.mask may return alpha_mask by reference; render must not write through it."""
    data = numpy.zeros((1, 16, 16), dtype="uint8") + 10
    alpha = numpy.zeros((16, 16), dtype="uint8") + 255
    alpha[:4, :4] = 0
    im = ImageData(data, alpha_mask=alpha.copy())
    before_alpha = im.alpha_mask.copy()
    before_data = im.array.copy()

    out = im.render(img_format="PNG", add_mask=True)
    assert out
    numpy.testing.assert_array_equal(im.alpha_mask, before_alpha)
    numpy.testing.assert_array_equal(im.array, before_data)

    # uint16 PNG rescales mask in utils.render — still must not touch alpha_mask
    alpha16 = numpy.zeros((16, 16), dtype="uint16") + 65535
    alpha16[:4, :4] = 0
    im16 = ImageData(
        numpy.zeros((1, 16, 16), dtype="uint16") + 1000, alpha_mask=alpha16.copy()
    )
    before_alpha16 = im16.alpha_mask.copy()
    im16.render(img_format="PNG", add_mask=True)
    numpy.testing.assert_array_equal(im16.alpha_mask, before_alpha16)


def test_render_does_not_mutate_with_colormap():
    """Colormap path uses array.data without a defensive copy."""
    data = numpy.zeros((1, 16, 16), dtype="uint8")
    data[0, 0, 0] = 1
    data[0, 1, 1] = 2
    cm = {
        0: (0, 0, 0, 255),
        1: (255, 0, 0, 255),
        2: (0, 255, 0, 200),
    }
    im = ImageData(data.copy())
    before = im.array.copy()
    out = im.render(img_format="PNG", colormap=cm, add_mask=True)
    assert out
    numpy.testing.assert_array_equal(im.array, before)

    out_no_mask = im.render(img_format="PNG", colormap=cm, add_mask=False)
    assert out_no_mask
    numpy.testing.assert_array_equal(im.array, before)


def test_render_repeated_is_stable():
    """Identity path shares the array buffer; repeated renders must stay identical."""
    data = numpy.arange(16 * 16, dtype="uint8").reshape(1, 16, 16)
    mask = numpy.zeros((1, 16, 16), dtype=bool)
    mask[0, :3, :3] = True
    im = ImageData(numpy.ma.MaskedArray(data, mask=mask))
    first = im.render(img_format="PNG", add_mask=True)
    second = im.render(img_format="PNG", add_mask=True)
    assert first == second
    third = im.render(img_format="PNG", add_mask=False)
    fourth = im.render(img_format="PNG", add_mask=False)
    assert third == fourth


def test_render_rescale_with_dataset_statistics_no_mutate():
    """Rescale via dataset_statistics must copy before mutate."""
    data = numpy.full((1, 16, 16), 0.25, dtype="float32")
    im = ImageData(data.copy(), dataset_statistics=[(0.0, 0.5)])
    before = im.array.copy()
    with pytest.warns(InvalidDatatypeWarning):
        out = im.render(img_format="PNG", add_mask=True)
    assert out
    numpy.testing.assert_array_equal(im.array, before)
    assert im.array.dtype == numpy.dtype("float32")


def test_render_webp_gray_expand_no_mutate():
    """WEBP 1-band→3-band expand must not write back into ImageData."""
    im = ImageData(numpy.zeros((1, 16, 16), dtype="uint8") + 7)
    before = im.array.copy()
    out = im.render(img_format="WEBP", add_mask=True)
    assert out
    numpy.testing.assert_array_equal(im.array, before)
    assert im.array.shape == (1, 16, 16)


@pytest.mark.parametrize(
    "dtype",
    ["uint8", "int8", "uint16", "int16", "uint32", "int32", "float32", "float64"],
)
def test_imageData_AutoRescalingAllTypes(dtype):
    """Test ImageData auto rescaling."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # Some InvalidDatatypeWarning will be emitted
        ImageData(numpy.zeros((1, 256, 256), dtype=dtype)).render(img_format="PNG")
        ImageData(numpy.zeros((1, 256, 256), dtype=dtype)).render(img_format="JPEG")
        ImageData(numpy.zeros((3, 256, 256), dtype=dtype)).render(img_format="WEBP")
        ImageData(numpy.zeros((3, 256, 256), dtype=dtype)).render(
            img_format="JP2OPENJPEG"
        )


def test_16bit_PNG():
    """Uint16 Mask value should be between 0 and 65535 for PNG."""
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0:10, 0:10] = True

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            category=NotGeoreferencedWarning,
            module="rasterio",
        )
        arr = numpy.ma.MaskedArray(numpy.zeros((1, 256, 256), dtype="uint16"))
        arr.mask = mask.copy()
        img = ImageData(arr).render(img_format="PNG")

        with rasterio.open(BytesIO(img)) as src:
            assert src.count == 2
            assert src.meta["dtype"] == "uint16"
            arr = src.read(2)
            assert arr.min() == 0
            assert arr.max() == 65535
            assert (arr[0:10, 0:10] == 0).all()
            assert (arr[11:, 11:] == 65535).all()

    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            category=NotGeoreferencedWarning,
            module="rasterio",
        )
        arr = numpy.ma.MaskedArray(numpy.zeros((3, 256, 256), dtype="uint16"))
        arr.mask = mask.copy()
        img = ImageData(arr).render(img_format="PNG")

        with rasterio.open(BytesIO(img)) as src:
            assert src.count == 4
            assert src.meta["dtype"] == "uint16"
            arr = src.read(4)
            assert arr.min() == 0
            assert arr.max() == 65535
            assert (arr[0:10, 0:10] == 0).all()
            assert (arr[11:, 11:] == 65535).all()


def test_merge_with_diffsize():
    """Make sure we raise a warning"""
    mask = numpy.zeros((256, 256), dtype="uint16") + 255
    mask[0:10, 0:10] = 0
    mask[10:11, 10:11] = 100

    with pytest.warns(UserWarning):
        img1 = ImageData(numpy.zeros((1, 256, 256)))
        img2 = ImageData(numpy.zeros((1, 128, 128)))
        img = ImageData.create_from_list([img1, img2])

    assert img.array.shape[0] == 2
    assert img.width == 256
    assert img.height == 256
    # input images are not modified
    assert img2.width == 128
    assert img2.height == 128
    assert img2.transform == ImageData(numpy.zeros((1, 128, 128))).transform

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        img1 = ImageData(numpy.zeros((1, 256, 256)))
        img2 = ImageData(numpy.zeros((1, 256, 256)))
        img = ImageData.create_from_list([img1, img2])


def test_pointdata_locked_georeferencing():
    """coordinates, crs and pixel_location are read-only."""
    pt = PointData(
        numpy.array([1, 2, 3]),
        coordinates=(10.0, 20.0),
        crs=CRS.from_epsg(4326),
        pixel_location=(5, 6),
    )

    with pytest.raises(attr.exceptions.FrozenAttributeError):
        pt.coordinates = (0.0, 0.0)

    with pytest.raises(attr.exceptions.FrozenAttributeError):
        pt.crs = CRS.from_epsg(3857)

    with pytest.raises(attr.exceptions.FrozenAttributeError):
        pt.pixel_location = (0, 0)

    assert pt.coordinates == (10.0, 20.0)
    assert pt.crs == CRS.from_epsg(4326)
    assert pt.pixel_location == (5, 6)

    # other attributes are still mutable
    pt.array = numpy.ma.MaskedArray([4, 5])
    pt.metadata = {"a": 1}
    pt.band_descriptions = ["red", "green"]
    assert pt.metadata == {"a": 1}


def test_imagedata_locked_georeferencing():
    """bounds, crs and transform are read-only, array keeps its spatial shape."""
    img = ImageData(
        numpy.zeros((1, 256, 256), dtype="uint8"),
        bounds=(0, 0, 256, 256),
        crs=CRS.from_epsg(3857),
    )
    transform = img.transform

    with pytest.raises(attr.exceptions.FrozenAttributeError):
        img.bounds = (0, 0, 10, 10)

    with pytest.raises(attr.exceptions.FrozenAttributeError):
        img.crs = CRS.from_epsg(4326)

    with pytest.raises(attr.exceptions.FrozenAttributeError):
        img.transform = transform

    # different spatial shape
    with pytest.raises(ValueError):
        img.array = numpy.zeros((1, 128, 128), dtype="uint8")

    assert img.array.shape == (1, 256, 256)
    assert img.transform == transform

    # same spatial shape (other band count/dtype) is allowed and goes through the converter
    img.array = numpy.ones((3, 256, 256), dtype="float32")
    assert isinstance(img.array, numpy.ma.MaskedArray)
    assert img.array.shape == (3, 256, 256)

    # 2D array are converted to 3D
    img.array = numpy.ones((256, 256), dtype="float32")
    assert img.array.shape == (1, 256, 256)

    # in-place methods still work
    img.rescale(in_range=((0, 1),))
    assert img.array.dtype == "uint8"
    assert img.transform == transform

    # other attributes are still mutable
    img.metadata = {"a": 1}
    img.band_descriptions = ["red"]
    assert img.metadata == {"a": 1}


def test_apply_expression():
    """Apply expression"""
    img = ImageData(numpy.zeros((2, 256, 256)))
    img2 = img.apply_expression("b1+b2")
    assert img.array.shape[0] == 2
    assert img.width == 256
    assert img.height == 256
    assert img.band_names == ["b1", "b2"]
    assert img2.array.shape[0] == 1
    assert img2.width == 256
    assert img2.height == 256
    assert img2.band_descriptions == ["b1+b2"]

    # a masked (nodata) input band must propagate through the expression, so a
    # result is masked when any contributing band is masked, for both
    # ImageData and PointData (see #965)
    masked_img = ImageData(
        numpy.ma.MaskedArray(
            numpy.zeros((2, 1, 1), dtype="int16"),
            mask=[[[True]], [[False]]],
        )
    )
    assert masked_img.apply_expression("b1+b2").array.mask.tolist() == [[[True]]]

    masked_pt = PointData(
        numpy.ma.MaskedArray(
            numpy.array([0, 5], dtype="int16"),
            mask=[True, False],
        )
    )
    assert masked_pt.apply_expression("b1+b2").array.mask.tolist() == [True]


def test_dataset_statistics():
    """Make statistics are preserved on expression"""
    data = numpy.zeros((2, 256, 256), dtype="uint8")
    data[0, 0:10, 0:10] = 0
    data[0, 10:11, 10:11] = 100
    data[1, 0:10, 0:10] = 100
    data[1, 10:11, 10:11] = 200
    img = ImageData(data, dataset_statistics=[(0, 100), (0, 200)])

    img2 = img.apply_expression("b1+b2")
    assert img2.dataset_statistics == [(0, 300)]

    img2 = img.apply_expression("b1+b2;b1*b2;b1/b1")
    assert img2.dataset_statistics == [(0, 300), (0, 20000), (0, 1)]
    assert img2.data[0].min() == 0
    assert img2.data[0].max() == 300
    assert img2.data[1].min() == 0
    assert img2.data[1].max() == 20000
    assert img2.data[2].min() == 0
    assert img2.data[2].max() == 1

    data = numpy.zeros((1, 256, 256), dtype="int16")
    data[0, 0:10, 0:10] = 0
    data[0, 10:11, 10:11] = 1

    with pytest.warns(InvalidDatatypeWarning):
        img = ImageData(data, dataset_statistics=[(0, 1)]).render(img_format="PNG")
        with MemoryFile(img) as mem:
            with mem.open() as dst:
                arr = dst.read(indexes=1)
                assert arr.min() == 0
                assert arr.max() == 255

    with pytest.warns(InvalidDatatypeWarning):
        img = ImageData(data).render(img_format="PNG")

        with MemoryFile(img) as mem:
            with mem.open() as dst:
                arr = dst.read(indexes=1)
                assert not arr.min() == 0
                assert not arr.max() == 255


def test_resize():
    """Resize ImageData and check original image"""
    data = numpy.zeros((3, 1024, 1024), dtype="uint8")
    img = ImageData(data)

    img_r = img.resize(256, 256)
    assert img_r.array.shape[0] == 3
    assert img_r.width == 256
    assert img_r.height == 256
    assert img.width == 1024
    assert img.height == 1024
    assert img_r.mask.shape == (256, 256)
    assert img.mask.shape == (1024, 1024)


def test_resize_max_array_size(monkeypatch):
    """Should raise MaxArraySizeError when the resized array is too big."""
    monkeypatch.setattr("rio_tiler.models.MAX_ARRAY_SIZE", 300_000)

    img = ImageData(numpy.zeros((3, 256, 256), dtype="uint8"))
    with pytest.raises(MaxArraySizeError):
        img.resize(1024, 1024)

    # Should not raise error when using a small output
    assert img.resize(128, 128).array.shape == (3, 128, 128)


def test_clip():
    """Resize ImageData and check original image"""
    data = numpy.zeros((3, 1024, 1024), dtype="int16")
    data[:, :, :] = 32767
    img = ImageData(data, crs="epsg:4326", bounds=(-180, -90, 180, 90))

    img_c = img.clip((-100, -50, 100, 50))
    assert img_c.array.shape[0] == 3
    assert img_c.bounds == (-100, -50, 100, 50)

    img.rescale(((0, 32767),))
    assert img.width == 1024
    assert img.height == 1024
    assert img.mask.shape == (1024, 1024)
    assert img.array.dtype == "uint8"

    # make sure the clipped image didn't change
    assert img_c.array.dtype == "int16"


def test_point_data():
    """Test Point Data Model."""
    pt = PointData(numpy.zeros((3), dtype="uint16"))
    assert pt.array.shape[0] == 3
    assert pt.data.shape == (3,)
    assert pt.mask.shape == (1,)
    assert pt._mask.tolist() == [True]
    assert pt.band_names == ["b1", "b2", "b3"]
    assert pt.nodata is None

    with pytest.raises(ValueError):
        PointData(numpy.zeros((3), dtype="uint16"), coordinates=(0,))

    for p in PointData(numpy.zeros((3), dtype="uint16")):
        assert p == 0

    pt1 = PointData(numpy.array([1, 2]))
    pt2 = pt1.apply_expression("b1+b2")
    assert pt1.array.shape[0] == 2
    assert pt1.band_names == ["b1", "b2"]
    assert pt2.array.shape[0] == 1
    assert pt2.band_descriptions == ["b1+b2"]

    pts = PointData.create_from_list([pt1, pt2])
    assert pts.data.tolist() == [1, 2, 3]
    assert pts.band_descriptions == ["b1", "b2", "b1+b2"]
    assert pts._mask.tolist() == [True]

    pts = PointData.create_from_list(
        [
            PointData(numpy.ma.MaskedArray([1], [0])),
            PointData(numpy.ma.MaskedArray([1], [1])),
        ]
    )
    assert pts.array.mask.tolist() == [False, True]
    assert pts._mask.tolist() == [False]

    pts = PointData.create_from_list(
        [
            PointData(numpy.ma.MaskedArray([1], [0])),
            PointData(numpy.ma.MaskedArray([1], [0])),
        ]
    )
    assert pts.array.mask.tolist() == [False, False]
    assert pts._mask.tolist() == [True]

    pts = PointData.create_from_list(
        [
            PointData(numpy.ma.MaskedArray([1], [1])),
            PointData(numpy.ma.MaskedArray([1], [1])),
        ]
    )
    assert pts.array.mask.tolist() == [True, True]
    assert pts._mask.tolist() == [False]

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list([])

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list(
            [
                PointData(numpy.ma.MaskedArray([1]), coordinates=(0, 0)),
                PointData(numpy.ma.MaskedArray([1]), coordinates=(0, 1)),
            ]
        )

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list(
            [
                PointData(
                    numpy.ma.MaskedArray([1]),
                    coordinates=(0, 0),
                    crs=CRS.from_epsg(3857),
                ),
                PointData(
                    numpy.ma.MaskedArray([1]),
                    coordinates=(0, 0),
                    crs=CRS.from_epsg(4326),
                ),
            ]
        )


def test_image_apply_colormap():
    """Apply colormap to the data."""
    cm = {0: (0, 0, 0, 255), 1: (255, 255, 255, 255)}
    im = ImageData(numpy.zeros((1, 256, 256), dtype="uint8")).apply_colormap(cm)
    assert im.data.shape == (3, 256, 256)
    assert im.data[:, 0, 0].tolist() == [0, 0, 0]
    assert im.mask[0, 0] == 255
    assert im._mask.all()

    cm = {0: (0, 0, 0, 255), 1: (255, 255, 255, 255)}
    data = numpy.zeros((1, 256, 256), dtype="uint8") + 1
    data[0, 0, 0] = 0

    im = ImageData(data)
    assert im.array.data.shape == (1, 256, 256)
    assert im.array.mask.shape == (1, 256, 256)

    im = im.apply_colormap(cm)
    # data[0, 1, 1] is 1 so after colormap it should be 255,255,255 and mask should be 255
    assert im.data[:, 1, 1].tolist() == [255, 255, 255]
    assert im.array.data.shape == (3, 256, 256)
    assert im.array.mask.shape == (3, 256, 256)
    assert im.mask[1, 1] == 255

    # data[0, 0, 0] is 0 so after colormap it should be 0,0,0 and mask should be 255 (based on the colormap Alpha value)
    assert im.data[:, 0, 0].tolist() == [0, 0, 0]
    assert im.mask[0, 0] == 255

    # Case 1
    # both input data has masked values
    cm = {0: (0, 0, 0, 255), 1: (255, 255, 255, 255)}
    arr = numpy.zeros((1, 256, 256), dtype="uint8") + 1
    arr[0, 0, 0] = 0

    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0, 0, 0] = True

    im = ImageData(numpy.ma.MaskedArray(arr, mask=mask)).apply_colormap(cm)
    assert im.data[:, 0, 0].tolist() == [0, 0, 0]
    assert im.array.mask[:, 1, 1].tolist() == [False, False, False]
    assert im.mask[1, 1] == 255

    assert im.array.mask[:, 0, 0].tolist() == [True, True, True]
    assert im.mask[0, 0] == 0

    # Case 2
    # both input data and colormaped data has masked values
    cm = {0: (255, 255, 255, 0), 1: (255, 255, 255, 255)}
    arr = numpy.zeros((1, 256, 256), dtype="uint8") + 1
    arr[0, 0, 0] = 0

    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0, 0, 0] = True
    im = ImageData(numpy.ma.MaskedArray(arr, mask=mask)).apply_colormap(cm)
    assert im.data[:, 0, 0].tolist() == [255, 255, 255]
    assert im.array.mask[:, 0, 0].tolist() == [True, True, True]
    assert im.mask[0, 0] == 0

    assert im.array.mask[:, 1, 1].tolist() == [False, False, False]
    assert im.mask[1, 1] == 255

    # Case 3
    # colormaped data has masked values
    cm = {0: (255, 255, 255, 0), 1: (255, 255, 255, 255)}
    arr = numpy.zeros((1, 256, 256), dtype="uint8") + 1
    arr[0, 0, 0] = 0

    mask = numpy.zeros((1, 256, 256), dtype="bool")
    im = ImageData(numpy.ma.MaskedArray(arr, mask=mask)).apply_colormap(cm)
    assert im.data[:, 0, 0].tolist() == [255, 255, 255]
    assert im.array.mask[:, 0, 0].tolist() == [True, True, True]
    assert im.mask[0, 0] == 0

    assert im.array.mask[:, 1, 1].tolist() == [False, False, False]
    assert im.mask[1, 1] == 255


def test_image_apply_colormap_partial():
    """Apply colormap with partial transparency."""
    cm = {
        0: (255, 255, 255, 0),  # masked
        1: (255, 255, 255, 50),  # partially masked
        2: (255, 255, 255, 255),  # not masked
    }

    arr = numpy.zeros((1, 256, 256), dtype="uint8") + 2
    arr[0, 1, 1] = 1
    arr[0, 0, 0] = 0

    # Full Valid data
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    im = ImageData(numpy.ma.MaskedArray(arr, mask=mask)).apply_colormap(cm)
    assert im.data[:, 0, 0].tolist() == [255, 255, 255]
    assert im.array.mask[:, 0, 0].tolist() == [True, True, True]
    assert im.mask[0, 0] == 0

    # Partial transparency is considered as a `masked` value
    assert im.array.mask[:, 1, 1].tolist() == [True, True, True]
    # But mask has partial alpha value
    assert im.mask[1, 1] == 50

    assert im.array.mask[:, 2, 2].tolist() == [False, False, False]
    assert im.mask[2, 2] == 255


def test_image_from_bytes():
    """Create ImageData from bytes."""
    im = ImageData(numpy.zeros((1, 256, 256), dtype="uint8"))
    assert im.data.shape == (1, 256, 256)

    im_r = ImageData.from_bytes(im.render(img_format="PNG", add_mask=True))
    assert im_r.data.shape == (1, 256, 256)
    assert im._mask.all()

    data = numpy.zeros((1, 256, 256), dtype="uint8")
    data[0:100, 0:100] = 1
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0:10, 0:10] = True
    img = ImageData(numpy.ma.MaskedArray(data, mask=mask))

    im = ImageData.from_bytes(img.render(img_format="PNG", add_mask=True))
    assert im.data.shape == (1, 256, 256)
    assert not im._mask.all()

    im = ImageData.from_bytes(img.render(img_format="PNG", add_mask=False))
    assert im.data.shape == (1, 256, 256)
    assert im._mask.all()

    im = ImageData.from_bytes(img.render(img_format="JPEG", add_mask=False))
    assert im.data.shape == (1, 256, 256)
    assert im._mask.all()


def test_2d_image():
    """Create Image Data from 2d array."""
    data = numpy.zeros((256, 256))
    im = ImageData(data)
    assert im.array.shape[0] == 1
    assert im.width == 256
    assert im.height == 256
    assert im._mask.all()


def test_apply_color_formula():
    """Test Apply color_formula."""
    data = numpy.random.randint(0, 16000, (3, 256, 256)).astype("uint16")
    img = ImageData(data)
    assert img.data.dtype == "uint16"

    img.apply_color_formula(
        "gamma b 1.85, gamma rg 1.95, sigmoidal rgb 35 0.13, saturation 1.15"
    )
    assert img.data.dtype == "uint8"
    assert img.array.shape[0] == 3
    assert img.width == 256
    assert img.height == 256


def test_imagedata_coverage():
    """test coverage array."""
    im = ImageData(
        numpy.ma.array((1, 2, 3, 4)).reshape((1, 2, 2)),
        crs="epsg:4326",
        bounds=(-180, -90, 180, 90),
    )
    poly = {
        "type": "Polygon",
        "coordinates": [
            [[-90.0, -45.0], [90.0, -45.0], [90.0, 45.0], [-90.0, 45.0], [-90.0, -45.0]]
        ],
    }
    coverage = im.get_coverage_array(poly)
    assert numpy.unique(coverage).tolist() == [0.25]

    coverage = im.get_coverage_array({"type": "Feature", "geometry": poly})
    assert numpy.unique(coverage).tolist() == [0.25]

    # non-default CRS
    poly = {
        "type": "Polygon",
        "coordinates": [
            [
                (-10018754.171394622, -5621521.486192066),
                (10018754.171394622, -5621521.486192066),
                (10018754.171394622, 5621521.486192066),
                (-10018754.171394622, 5621521.486192066),
                (-10018754.171394622, -5621521.486192066),
            ]
        ],
    }

    coverage = im.get_coverage_array(poly, shape_crs="epsg:3857")
    assert numpy.unique(coverage).tolist() == [0.25]

    coverage = im.get_coverage_array(
        {"type": "Feature", "geometry": poly}, shape_crs="epsg:3857"
    )
    assert numpy.unique(coverage).tolist() == [0.25]

    # polygon with diagonal cut - requires higher cover_scale
    im = ImageData(
        numpy.ma.array((1, 2, 3, 4)).reshape((1, 2, 2)),
        crs="epsg:4326",
        bounds=(-180, -90, 180, 90),
    )
    poly = {
        "type": "Polygon",
        "coordinates": [[[-90.0, -45.0], [90.0, -45.0], [-90.0, 45.0], [-90.0, -45.0]]],
    }

    coverage = im.get_coverage_array(poly, cover_scale=1000)
    assert numpy.round(numpy.unique(coverage), decimals=3).tolist() == [0, 0.125, 0.25]


def test_image_encoding_error():
    """Test ImageData error when using bad data array shape."""
    with pytest.raises(InvalidFormat):
        ImageData(numpy.zeros((5, 256, 256), dtype="uint8")).render(img_format="PNG")


def test_image_reproject():
    """Test basic reproject functionality."""
    data = numpy.zeros((1, 256, 256), dtype="uint8")
    data[0:256, 0:256] = 1
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0:100, 0:100] = True

    # Create test image with WGS84 CRS
    src_crs = CRS.from_epsg(4326)
    img = ImageData(
        numpy.ma.MaskedArray(data=data, mask=mask),
        crs=src_crs,
        bounds=(-95, 43, -92, 45),
        metadata={"test": "value"},
        band_names=["band1"],
    )

    # Test re-projection to Web Mercator
    dst_crs = CRS.from_epsg(3857)

    reprojected = img.reproject(dst_crs)
    assert reprojected.crs == dst_crs
    assert reprojected.array.shape[0] == 1
    assert reprojected.width != 256
    assert reprojected.height != 256
    assert reprojected.array[0, 0, 0].data == 0
    assert reprojected.array.data[0, -10, -10] == 1
    assert reprojected.array.mask.shape[0] == 1
    assert reprojected.array.mask[0, 0, 0]
    assert not reprojected.array.mask[0, -10, -10]
    assert reprojected.metadata == img.metadata
    assert reprojected.band_names == img.band_names

    # Test no re-projection when CRS is the same
    same_crs = img.reproject(src_crs)
    assert same_crs.crs == src_crs
    assert same_crs.transform == img.transform
    numpy.testing.assert_array_equal(same_crs.array, img.array)

    # Test with different resampling method
    reprojected_bilinear = img.reproject(dst_crs, reproject_method="bilinear")
    with numpy.testing.assert_raises(AssertionError):
        numpy.testing.assert_array_equal(reprojected_bilinear.array, img.array)

    # With MultiBands
    data = numpy.zeros((3, 256, 256), dtype="uint8")
    data[:, 0:256, 0:256] = 1
    mask = numpy.zeros((3, 256, 256), dtype="bool")
    mask[:, 0:100, 0:100] = True

    img = ImageData(
        numpy.ma.MaskedArray(data=data, mask=mask),
        crs=src_crs,
        bounds=(-95, 43, -92, 45),
    )

    reprojected = img.reproject(dst_crs)
    assert reprojected.crs == dst_crs
    assert reprojected.array.shape[0] == 3
    assert reprojected.width != 256
    assert reprojected.height != 256
    assert reprojected.array.data[:, 0, 0].tolist() == [0, 0, 0]
    assert reprojected.array.data[:, -10, -10].tolist() == [1, 1, 1]
    assert reprojected.array.mask.shape[0] == 3
    assert reprojected.array.mask[:, 0, 0].tolist() == [True, True, True]
    assert reprojected.array.mask[:, -10, -10].tolist() == [False, False, False]


def test_imageData_to_raster(tmp_path):
    """Test ImageData to raster"""
    ImageData(numpy.zeros((1, 256, 256), dtype="float32")).to_raster(tmp_path / "img.tif")
    with rasterio.open(tmp_path / "img.tif") as src:
        assert src.count == 2
        assert src.profile["driver"] == "GTiff"

    ImageData(numpy.zeros((1, 256, 256), dtype="float32")).to_raster(
        tmp_path / "img.tif", driver="GTiff"
    )
    with rasterio.open(tmp_path / "img.tif") as src:
        assert src.count == 2
        assert src.profile["driver"] == "GTiff"

    # case insensitive GTiff
    ImageData(numpy.zeros((1, 256, 256), dtype="float32")).to_raster(
        tmp_path / "img.tif", driver="gtiff"
    )
    with rasterio.open(tmp_path / "img.tif") as src:
        assert src.count == 2
        assert src.profile["driver"] == "GTiff"

    ImageData(numpy.zeros((1, 256, 256), dtype="float32"), nodata=0).to_raster(
        tmp_path / "img.tif", driver="GTiff"
    )
    with rasterio.open(tmp_path / "img.tif") as src:
        assert src.count == 1
        assert src.profile["driver"] == "GTiff"
        assert src.profile["nodata"] == 0

    ImageData(numpy.zeros((3, 256, 256), dtype="uint8")).to_raster(
        tmp_path / "img.tif", driver="PNG"
    )
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            category=NotGeoreferencedWarning,
            module="rasterio",
        )
        with rasterio.open(tmp_path / "img.tif") as src:
            assert src.count == 4
            assert src.profile["driver"] == "PNG"


def test_image_post_process():
    """Test post_process functionality."""
    data = numpy.zeros((3, 256, 256), dtype="int16")
    data[:, 100:256, 100:256] = 32767
    mask = numpy.zeros((3, 256, 256), dtype="bool")
    mask[0:50, 0:50] = True

    cf = "gamma b 1.85, gamma rg 1.95, sigmoidal rgb 35 0.13, saturation 1.15"

    img = ImageData(
        numpy.ma.MaskedArray(data=data, mask=mask),
    )
    img_p = img.post_process(color_formula=cf)
    assert img_p.array.dtype == "uint8"
    assert img.array.dtype == "int16"

    img_p = img.post_process(in_range=((0, 32767),))
    assert img_p.array.dtype == "uint8"
    assert img.array.dtype == "int16"


def test_image_rescale():
    """Test basic rescale functionality."""
    data = numpy.zeros((1, 256, 256), dtype="int16")
    data[:, 100:256, 100:256] = 32767
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0:50, 0:50] = True

    img = ImageData(numpy.ma.MaskedArray(data=data, mask=mask))
    img.rescale(((0, 32767),))
    assert img.array[0, 255, 255] == 255
    assert img.array[0, 60, 60] == 0


def test_mask_values():
    """test mask values."""
    data = numpy.zeros((1, 256, 256), dtype="int16")
    data[:, 100:256, 100:256] = 32767
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0:50, 0:50] = True
    img = ImageData(
        numpy.ma.MaskedArray(data=data, mask=mask),
    )
    assert img.mask[0, 0] == -32768
    assert img.mask[255, 255] == 32767
    with pytest.warns(InvalidDatatypeWarning) as w:
        img.render(img_format="PNG")
        assert len(w.list) == 1

    data = numpy.zeros((1, 256, 256), dtype="uint16")
    data[:, 100:256, 100:256] = 65535
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0:50, 0:50] = True
    img = ImageData(
        numpy.ma.MaskedArray(data=data, mask=mask),
    )
    assert img.mask[0, 0] == 0
    assert img.mask[255, 255] == 65535
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        img.render(img_format="PNG")


def test_alpha_band():
    """Test ImageData with Alpha Band"""
    arr = numpy.zeros((1, 256, 256), dtype="uint8")
    arr[0, 50:100, :] = 50
    arr[0, 100:150, :] = 100
    arr[0, 150:200, :] = 150
    arr[0, 200:, :] = 200

    # Full Valid data
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0, 0:100, 0:100] = True

    data = numpy.ma.MaskedArray(arr, mask=mask)

    # Invalid shape
    with pytest.raises(ValueError):
        ImageData(
            data,
            alpha_mask=numpy.zeros((512, 512), dtype="uint8"),
        )

    # Invalid Datatype
    with pytest.raises(ValueError):
        ImageData(
            data,
            alpha_mask=numpy.zeros((256, 256), dtype="uint16"),
        )

    # Alpha mask with partial transparency
    alpha = numpy.zeros((256, 256), dtype="uint8") + 255
    alpha[0:100, 0:100] = 0
    alpha[0:50, 0:50] = 150  # Partial transparency

    im = ImageData(data, alpha_mask=alpha, bounds=(-180, -90, 180, 90))
    numpy.testing.assert_array_equal(im.mask, im.alpha_mask)

    imr = im.resize(100, 100)
    assert imr.alpha_mask.shape == (100, 100)

    imr = im.clip((0, 0, 180, 90))
    assert imr.array.shape == (1, 128, 128)
    assert imr.alpha_mask.shape == (128, 128)

    # ColorFormula/Rescale
    data = numpy.random.randint(0, 16000, (3, 256, 256)).astype("uint16")
    alpha = numpy.zeros((256, 256), dtype="uint16") + 65535
    alpha[0:100, 0:100] = 30000  # Partial transparency
    alpha[0:50, 0:50] = 0
    im = ImageData(data, alpha_mask=alpha)
    imp = im.post_process(
        color_formula="gamma b 1.85, gamma rg 1.95, sigmoidal rgb 35 0.13, saturation 1.15"
    )
    assert imp.alpha_mask.dtype == "uint8"
    assert imp.alpha_mask[0, 0] == 0
    assert imp.alpha_mask[50, 50] == 116
    assert imp.alpha_mask[100, 100] == 255

    imp = im.post_process(in_range=((0, 30000),))
    assert imp.alpha_mask.dtype == "uint8"
    assert imp.alpha_mask[0, 0] == 0
    assert imp.alpha_mask[50, 50] == 116
    assert imp.alpha_mask[100, 100] == 255

    # ColorMap
    cm = {
        0: (255, 255, 255, 0),  # transparent
        50: (255, 0, 255, 50),  # partially transparent
        100: (255, 255, 0, 255),  # not transparent
        150: (255, 0, 0, 255),  # not transparent
        200: (0, 255, 255, 255),  # not transparent
    }
    arr = numpy.zeros((1, 256, 256), dtype="uint8") + 200
    arr[0, 0:50, :] = 0
    arr[0, 50:100, :] = 50
    arr[0, 100:150, :] = 100
    arr[0, 150:200, :] = 150
    mask = numpy.zeros((1, 256, 256), dtype="bool")
    mask[0, 0:10, 0:10] = True
    data = numpy.ma.MaskedArray(arr, mask=mask)
    alpha = numpy.zeros((256, 256), dtype="uint8")
    im = ImageData(data, alpha_mask=alpha)

    # alpha will be ignored when applying colormap
    with pytest.warns(UserWarning):
        im_colormaped = im.apply_colormap(cm)

    # make sure array is still masked
    assert im_colormaped.array.mask[0, 0, 0]
    assert im_colormaped.mask[0, 0] == 0

    # full transparency from alpha result in masked value
    assert im_colormaped.array.mask[0, 20, 20]
    # full transparency from alpha
    assert im_colormaped.mask[20, 20] == 0

    # partial transparency from alpha result in masked value
    assert im_colormaped.array.mask[0, 50, 20]
    # partial transparency from alpha
    assert im_colormaped.mask[50, 20] == 50

    # no transparency
    assert not im_colormaped.array.mask[0, 100, 20]
    assert im_colormaped.mask[100, 20] == 255


def _nd_image(shape=(2, 3, 10, 12), **kwargs) -> ImageData:
    """Create a N-D ImageData."""
    arr = numpy.ma.MaskedArray(
        numpy.arange(numpy.prod(shape), dtype="float32").reshape(shape)
    )
    arr.mask = numpy.zeros(shape, dtype="bool")
    return ImageData(arr, bounds=(0, 0, 12, 10), crs=CRS.from_epsg(4326), **kwargs)


def test_nd_image_metadata():
    """N-D ImageData have per-dimension metadata."""
    img = _nd_image()
    assert img.is_nd
    assert img.array.shape[0] == 2
    assert img.array.shape[1] == 3
    assert img.height == 10
    assert img.width == 12
    assert img.dimensions == ["1d", "2d", "y", "x"]
    assert img.band_names == {"1d": ["1d1", "1d2"], "2d": ["2d1", "2d2", "2d3"]}
    assert img.band_descriptions == {"1d": ["1d1", "1d2"], "2d": ["2d1", "2d2", "2d3"]}

    img = _nd_image(
        dimensions=["time", "z", "y", "x"],
        band_descriptions={"time": ["2025-01-01", "2025-02-01"], "z": ["0", "10", "20"]},
    )
    assert img.band_names == {"time": ["time1", "time2"], "z": ["z1", "z2", "z3"]}
    assert img.band_descriptions == {
        "time": ["2025-01-01", "2025-02-01"],
        "z": ["0", "10", "20"],
    }

    # 3D data are not N-D
    img = ImageData(numpy.zeros((2, 4, 4)))
    assert not img.is_nd
    assert img.band_names == ["b1", "b2"]


def test_nd_image_mask():
    """N-D mask is merged over all the leading dimensions."""
    img = _nd_image()
    img.array.mask[:, :, 0, 0] = True
    img.array.mask[0, 0, 1, 1] = True

    assert img.mask.shape == (10, 12)
    assert not img._mask[0, 0]
    # one value is masked but the others are valid so the pixel is valid
    assert img._mask[1, 1]


def test_nd_image_not_supported():
    """3D only methods raise for N-D data."""
    img = _nd_image()

    with pytest.raises(ValueError, match="only supports 3D"):
        img.apply_expression("b1+b2")

    with pytest.raises(ValueError, match="only supports 3D"):
        img.statistics()

    with pytest.raises(ValueError, match="only supports 3D"):
        img.apply_colormap({0: (0, 0, 0, 255)})

    with pytest.raises(ValueError, match="only supports 3D"):
        img.apply_color_formula("gamma r 1.5")

    with pytest.raises(ValueError, match="only supports 3D"):
        img.rescale(((0, 100),))

    with pytest.raises(ValueError, match="only supports 3D"):
        img.data_as_image()

    with pytest.raises(ValueError, match="only supports 3D"):
        img.to_raster("img.tif")

    with pytest.raises(ValueError):
        ImageData.create_from_list([img, img])

    # single N-D image is returned as is
    assert ImageData.create_from_list([img]) is img


def test_nd_image_render():
    """N-D ImageData can only be rendered as NPY/NPZ."""
    img = _nd_image()

    with pytest.raises(ValueError, match="only `NPY` and `NPZ`"):
        img.render(img_format="PNG")

    with pytest.raises(ValueError, match="NPZ"):
        img.render(img_format="NPY")

    content = img.render(img_format="NPY", add_mask=False)
    numpy.testing.assert_array_equal(numpy.load(BytesIO(content)), img.array.data)

    content = img.render(img_format="NPZ")
    with numpy.load(BytesIO(content)) as npz:
        numpy.testing.assert_array_equal(npz["data"], img.array.data)
        assert npz["mask"].shape == (10, 12)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"band_descriptions": ["b1"]},
        {"band_names": ["b1"]},
        # missing dimensions
        {"dimensions": ["1d"]},
        {"band_names": {"time": ["time1"]}},
        {"band_descriptions": {"time": ["time1"]}},
        # too many dimensions
        {"dimensions": ["1d", "2d", "3d"]},
        {"band_names": {"time": ["time1"], "z": ["z1"], "b": ["b1"]}},
        {"band_descriptions": {"time": ["time1"], "z": ["z1"], "b": ["b1"]}},
    ],
)
def test_nd_image_data_errors(kwargs):
    """Test N-D ImageData asserting errors."""
    with pytest.raises(AssertionError):
        _nd_image(**kwargs)


def test_nd_point_data():
    """N-D PointData."""
    pt = PointData(
        numpy.ma.MaskedArray(numpy.zeros((2, 3))),
        dimensions=["time", "z"],
        band_descriptions={"time": ["a", "b"], "z": ["0", "10", "20"]},
    )
    assert pt.is_nd
    assert pt.array.shape[0] == 2
    assert pt.band_names == {"time": ["time1", "time2"], "z": ["z1", "z2", "z3"]}
    assert pt.band_descriptions == {"time": ["a", "b"], "z": ["0", "10", "20"]}
    assert pt.mask.shape == (1,)

    pt = PointData(numpy.ma.MaskedArray(numpy.zeros((2, 3))), dimensions=["time", "z"])
    assert pt.band_names == {"time": ["time1", "time2"], "z": ["z1", "z2", "z3"]}
    assert pt.band_descriptions == {"time": ["time1", "time2"], "z": ["z1", "z2", "z3"]}

    pt = PointData(numpy.ma.MaskedArray(numpy.zeros((2, 3))))
    assert pt.dimensions == ["1d", "2d"]
    assert pt.band_names == {"1d": ["1d1", "1d2"], "2d": ["2d1", "2d2", "2d3"]}
    assert pt.band_descriptions == {"1d": ["1d1", "1d2"], "2d": ["2d1", "2d2", "2d3"]}

    with pytest.raises(ValueError):
        pt.apply_expression("b1+b2")

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list([pt, pt])

    assert PointData.create_from_list([pt]) is pt


@pytest.mark.parametrize(
    "kwargs",
    [
        {"band_descriptions": ["b1"]},
        {"band_names": ["b1"]},
        # missing dimensions
        {"dimensions": ["1d"]},
        {"band_names": {"time": ["time1"]}},
        {"band_descriptions": {"time": ["time1"]}},
        # too many dimensions
        {"dimensions": ["1d", "2d", "3d"]},
        {"band_names": {"time": ["time1"], "z": ["z1"], "b": ["b1"]}},
        {"band_descriptions": {"time": ["time1"], "z": ["z1"], "b": ["b1"]}},
    ],
)
def test_nd_point_data_errors(kwargs):
    """Test N-D PointData asserting errors."""
    with pytest.raises(AssertionError):
        PointData(numpy.ma.MaskedArray(numpy.zeros((2, 3))), **kwargs)


def test_nd_image_reduce():
    """Reduce N-D ImageData along a non-spatial dimension."""
    img = _nd_image(
        dimensions=["time", "z", "y", "x"],
        band_descriptions={"time": ["2025-01-01", "2025-02-01"], "z": ["0", "10", "20"]},
    )
    # masked in all time slices
    img.array.mask[:, 0, 0, 0] = True
    # masked in one time slice
    img.array.mask[0, 0, 1, 1] = True

    reduced = img.reduce("time", numpy.ma.mean)
    assert not reduced.is_nd
    assert reduced.array.shape == (3, 10, 12)
    assert reduced.dimensions == ["z", "y", "x"]
    assert reduced.metadata["reduced"] == ["time"]
    assert "reduced" not in img.metadata
    assert reduced.band_names == ["z1", "z2", "z3"]
    assert reduced.band_descriptions == ["0", "10", "20"]
    assert reduced.bounds == img.bounds
    assert reduced.crs == img.crs
    numpy.testing.assert_array_equal(
        reduced.array.data[1:], numpy.ma.mean(img.array, axis=0).data[1:]
    )
    assert reduced.array.mask[0, 0, 0]
    assert not reduced.array.mask[0, 1, 1]
    assert reduced.array[0, 1, 1] == img.array[1, 0, 1, 1]

    # 3D methods are now available
    assert reduced.apply_expression("z1+z2").array.shape == (1, 10, 12)

    reduced = img.reduce("z", numpy.ma.max)
    assert reduced.array.shape == (2, 10, 12)
    assert reduced.dimensions == ["time", "y", "x"]
    assert reduced.band_descriptions == ["2025-01-01", "2025-02-01"]

    # 5D -> 4D keeps per-dimension metadata
    img = _nd_image(shape=(2, 3, 4, 10, 12))
    reduced = img.reduce("2d", numpy.ma.mean)
    assert reduced.is_nd
    assert reduced.array.shape == (2, 4, 10, 12)
    assert reduced.dimensions == ["1d", "3d", "y", "x"]
    assert reduced.band_names == {
        "1d": ["1d1", "1d2"],
        "3d": ["3d1", "3d2", "3d3", "3d4"],
    }

    # 3D -> single band
    img = ImageData(numpy.ma.MaskedArray(numpy.ones((3, 4, 4))))
    reduced = img.reduce("b", numpy.ma.sum)
    assert reduced.array.shape == (1, 4, 4)
    assert reduced.dimensions == ["b", "y", "x"]
    assert reduced.band_names == ["b1"]
    assert reduced.array[0, 0, 0] == 3

    with pytest.raises(ValueError):
        img.reduce("time", numpy.ma.mean)

    with pytest.raises(ValueError):
        img.reduce("y", numpy.ma.mean)


def test_nd_point_data_reduce():
    """Reduce N-D PointData along a dimension."""
    pt = PointData(
        numpy.ma.MaskedArray(numpy.arange(6).reshape(2, 3)),
        dimensions=["time", "z"],
        band_descriptions={"time": ["a", "b"], "z": ["0", "10", "20"]},
        coordinates=(0, 0),
    )
    reduced = pt.reduce("time", numpy.ma.max)
    assert not reduced.is_nd
    assert reduced.dimensions == ["z"]
    assert reduced.band_names == ["z1", "z2", "z3"]
    assert reduced.band_descriptions == ["0", "10", "20"]
    assert reduced.coordinates == (0, 0)
    numpy.testing.assert_array_equal(reduced.array, [3, 4, 5])

    reduced = reduced.reduce("z", numpy.ma.sum)
    assert reduced.array.shape == (1,)
    assert reduced.dimensions == ["z"]
    assert reduced.band_names == ["z1"]
    assert reduced.array[0] == 12
    assert reduced.metadata["reduced"] == ["time", "z"]

    with pytest.raises(ValueError):
        pt.reduce("b", numpy.ma.mean)


def test_image_create_from_list_stack_on_dim():
    """Stack ImageData along a new dimension."""
    img1 = ImageData(
        numpy.ma.MaskedArray(numpy.zeros((2, 10, 10))),
        dimensions=["time", "y", "x"],
        band_descriptions=["2025-01-01", "2025-02-01"],
        crs=CRS.from_epsg(4326),
        bounds=(-180, -90, 180, 90),
    )
    img2 = ImageData(
        numpy.ma.MaskedArray(numpy.ones((2, 10, 10))),
        dimensions=["time", "y", "x"],
        band_descriptions=["2025-01-01", "2025-02-01"],
    )

    img = ImageData.create_from_list([img1, img2], stack_on_dim="assets")
    assert img.is_nd
    assert img.dimensions == ["assets", "time", "y", "x"]
    assert img.array.shape == (2, 2, 10, 10)
    assert img.band_names == {
        "assets": ["assets1", "assets2"],
        "time": ["time1", "time2"],
    }
    assert img.band_descriptions == {
        "assets": ["assets1", "assets2"],
        "time": ["2025-01-01", "2025-02-01"],
    }
    assert img.crs == img1.crs
    assert img.bounds == img1.bounds
    assert not img.dataset_statistics
    assert img.array[0].sum() == 0
    assert img.array[1].sum() == 2 * 10 * 10

    # default is still concatenation
    img = ImageData.create_from_list([img1, img2])
    assert img.dimensions == ["time", "y", "x"]
    assert img.array.shape == (4, 10, 10)

    # single image still gets the new dimension
    img = ImageData.create_from_list([img1], stack_on_dim="assets")
    assert img.dimensions == ["assets", "time", "y", "x"]
    assert img.array.shape == (1, 2, 10, 10)

    # N-D data
    img = ImageData.create_from_list(
        [_nd_image(shape=(2, 3, 10, 12)), _nd_image(shape=(2, 3, 10, 12))],
        stack_on_dim="variables",
    )
    assert img.dimensions == ["variables", "1d", "2d", "y", "x"]
    assert img.array.shape == (2, 2, 3, 10, 12)
    assert img.band_names == {
        "variables": ["variables1", "variables2"],
        "1d": ["1d1", "1d2"],
        "2d": ["2d1", "2d2", "2d3"],
    }

    # different sizes are resized to the max width/height
    with pytest.warns(UserWarning):
        img = ImageData.create_from_list(
            [_nd_image(shape=(2, 3, 10, 12)), _nd_image(shape=(2, 3, 5, 6))],
            stack_on_dim="variables",
        )
    assert img.array.shape == (2, 2, 3, 10, 12)

    # stack then reduce
    img = ImageData.create_from_list([img1, img2], stack_on_dim="assets")
    reduced = img.reduce("assets", numpy.ma.mean)
    assert reduced.dimensions == ["time", "y", "x"]
    assert reduced.band_descriptions == ["2025-01-01", "2025-02-01"]
    assert reduced.array[0, 0, 0] == 0.5

    # dimension already exists
    with pytest.raises(ValueError):
        ImageData.create_from_list([img1, img2], stack_on_dim="time")

    # different dimensions
    with pytest.raises(ValueError):
        ImageData.create_from_list(
            [img1, ImageData(numpy.ma.MaskedArray(numpy.zeros((2, 10, 10))))],
            stack_on_dim="assets",
        )

    # different non-spatial shapes
    with pytest.raises(ValueError):
        ImageData.create_from_list(
            [
                img1,
                ImageData(
                    numpy.ma.MaskedArray(numpy.zeros((3, 10, 10))),
                    dimensions=["time", "y", "x"],
                ),
            ],
            stack_on_dim="assets",
        )


def test_point_create_from_list_stack_on_dim():
    """Stack PointData along a new dimension."""
    pt1 = PointData(
        numpy.ma.MaskedArray([1, 2]),
        dimensions=["time"],
        band_descriptions=["2025-01-01", "2025-02-01"],
        coordinates=(0, 0),
        crs=CRS.from_epsg(4326),
    )
    pt2 = PointData(
        numpy.ma.MaskedArray([3, 4]),
        dimensions=["time"],
        band_descriptions=["2025-01-01", "2025-02-01"],
        coordinates=(0, 0),
        crs=CRS.from_epsg(4326),
    )

    pt = PointData.create_from_list([pt1, pt2], stack_on_dim="variables")
    assert pt.is_nd
    assert pt.dimensions == ["variables", "time"]
    assert pt.array.tolist() == [[1, 2], [3, 4]]
    assert pt.band_names == {
        "variables": ["variables1", "variables2"],
        "time": ["time1", "time2"],
    }
    assert pt.band_descriptions == {
        "variables": ["variables1", "variables2"],
        "time": ["2025-01-01", "2025-02-01"],
    }
    assert pt.coordinates == (0, 0)

    # default is still concatenation
    pt = PointData.create_from_list([pt1, pt2])
    assert pt.dimensions == ["time"]
    assert pt.array.tolist() == [1, 2, 3, 4]

    # single point still gets the new dimension
    pt = PointData.create_from_list([pt1], stack_on_dim="variables")
    assert pt.array.shape == (1, 2)

    # stack then reduce
    pt = PointData.create_from_list([pt1, pt2], stack_on_dim="variables")
    reduced = pt.reduce("time", numpy.ma.max)
    assert reduced.dimensions == ["variables"]
    assert reduced.array.tolist() == [2, 4]

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list([pt1, pt2], stack_on_dim="time")

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list(
            [pt1, PointData(numpy.ma.MaskedArray([1, 2]), coordinates=(0, 0))],
            stack_on_dim="variables",
        )

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list(
            [
                pt1,
                PointData(
                    numpy.ma.MaskedArray([1, 2, 3]),
                    dimensions=["time"],
                    coordinates=(0, 0),
                ),
            ],
            stack_on_dim="variables",
        )


def test_create_from_list_stack_on_dim_2d():
    """2D data (single `b` band) are stacked directly on the new dimension."""
    img1 = ImageData(numpy.ma.MaskedArray(numpy.zeros((1, 10, 10))))
    img2 = ImageData(numpy.ma.MaskedArray(numpy.ones((1, 10, 10))))

    img = ImageData.create_from_list([img1, img2], stack_on_dim="variables")
    assert not img.is_nd
    assert img.dimensions == ["variables", "y", "x"]
    assert img.array.shape == (2, 10, 10)
    assert img.band_names == ["variables1", "variables2"]
    assert img.band_descriptions == ["variables1", "variables2"]
    assert img.array[:, 0, 0].tolist() == [0, 1]
    # 3D methods are available
    assert img.apply_expression("variables2-variables1").array[0, 0, 0] == 1

    img = ImageData.create_from_list([img1], stack_on_dim="variables")
    assert img.dimensions == ["variables", "y", "x"]
    assert img.array.shape == (1, 10, 10)

    # multi-bands `b` data get a new dimension
    img3 = ImageData(numpy.ma.MaskedArray(numpy.zeros((2, 10, 10))))
    img = ImageData.create_from_list([img3, img3], stack_on_dim="variables")
    assert img.dimensions == ["variables", "b", "y", "x"]
    assert img.array.shape == (2, 2, 10, 10)

    # single band data with a named dimension get a new dimension
    img4 = ImageData(
        numpy.ma.MaskedArray(numpy.zeros((1, 10, 10))), dimensions=["time", "y", "x"]
    )
    img = ImageData.create_from_list([img4, img4], stack_on_dim="variables")
    assert img.dimensions == ["variables", "time", "y", "x"]
    assert img.array.shape == (2, 1, 10, 10)

    # can't mix 2D and 3D data
    with pytest.raises(ValueError):
        ImageData.create_from_list([img1, img3], stack_on_dim="variables")

    pt1 = PointData(numpy.ma.MaskedArray([1]), coordinates=(0, 0))
    pt2 = PointData(numpy.ma.MaskedArray([2]), coordinates=(0, 0))
    pt = PointData.create_from_list([pt1, pt2], stack_on_dim="variables")
    assert not pt.is_nd
    assert pt.dimensions == ["variables"]
    assert pt.array.tolist() == [1, 2]
    assert pt.band_names == ["variables1", "variables2"]
    assert pt.band_descriptions == ["variables1", "variables2"]

    pt3 = PointData(numpy.ma.MaskedArray([1, 2]), coordinates=(0, 0))
    pt = PointData.create_from_list([pt3, pt3], stack_on_dim="variables")
    assert pt.dimensions == ["variables", "b"]
    assert pt.array.shape == (2, 2)

    with pytest.raises(InvalidPointDataError):
        PointData.create_from_list([pt1, pt3], stack_on_dim="variables")


def test_image_reproject_uncovered_area_is_masked():
    """Output pixels not covered by the source are masked.

    A UTM 60N image crossing the antimeridian reprojected to EPSG:4326 spans the
    whole world; GDAL skips the output chunks with no source pixels, which must
    stay masked (not valid zeros).
    """
    img = ImageData(
        numpy.ma.MaskedArray(numpy.ones((1, 200, 200), dtype="int32")),
        crs=CRS.from_epsg(32660),
        bounds=(186300.0, 6873300.0, 1086300.0, 7773300.0),
    )
    reprojected = img.reproject(CRS.from_epsg(4326))
    w, _, e, _ = reprojected.bounds
    assert e - w > 359  # whole world width
    valid = ~numpy.ma.getmaskarray(reprojected.array)
    assert 0 < valid.mean() < 0.1
    assert (reprojected.array.data[valid] == 1).all()
