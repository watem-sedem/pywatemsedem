import tempfile
from pathlib import Path

import numpy as np
import pytest
from conftest import geodata

from pywatemsedem.geo.rasterproperties import RasterProperties
from pywatemsedem.geo.rasters import RasterFile, RasterMemory, TemporalRaster
from pywatemsedem.geo.utils import load_raster


def test_rastermemory():
    """Test functionalities of RasterMemory class."""

    # mask a certain part of the raster.
    arr, profile = load_raster(geodata.rst_example)
    arr_mask, profile_mask = load_raster(geodata.rst_mask)

    # rasterproperties
    rp = RasterProperties.from_rasterio(profile)
    raster = RasterMemory(arr, rp)

    # test write
    tiff_temp = tempfile.NamedTemporaryFile(suffix=".tif").name
    assert raster.write(tiff_temp, format="tiff", dtype=np.float64)
    tiff_temp = tempfile.NamedTemporaryFile(suffix=".rst").name
    assert raster.write(tiff_temp, dtype=np.int32)
    assert raster.write(tiff_temp, dtype="int32")
    with pytest.raises(
        NotImplementedError, match=r"Format 'test' not implemented in pywatemsedem\."
    ):
        raster.write(tiff_temp, format="test")
    # enable mask to be in same nodata
    arr_mask = arr_mask.astype(np.float64)
    # feed wrong format
    with pytest.raises(TypeError, match=r"in format 'tiff' with '.rst' extension\."):
        raster.write(tiff_temp, format="tiff")

    assert raster.arr.shape[0] == 286
    assert raster.arr.shape[1] == 458
    raster.mask(arr_mask)
    assert rp.nodata in raster.arr

    # mask array has wrong size
    arr_mask_w = np.vstack([arr_mask, arr_mask[-1, :]])
    with pytest.raises(
        IOError, match=r"Mask array has different size from input array"
    ):
        raster = RasterMemory(arr, rp)
        raster.mask(arr_mask_w)

    # wrong values in mask
    arr_mask[arr_mask == 1] = 2
    arr_mask[arr_mask == rp.nodata] = 100
    with pytest.raises(
        ValueError, match=r"Mask array should have values 1 \(no mask\) and"
    ):
        raster = RasterMemory(arr, rp)
        raster.mask(arr_mask)

    # mask leads to a nodata raster
    arr_mask = np.zeros(raster.arr.shape, dtype=np.float32)
    arr_mask[0, 0] = 1
    arr = raster.arr
    arr[0, 0] = rp.nodata
    with pytest.raises(
        ValueError,
        match=r"Array after masking has only nodata values/is empty. "
        r"Please check your mask/input array.",
    ):
        raster = RasterMemory(arr, rp)
        raster.mask(arr_mask)

    # feed wrong number of dimensions
    arr = raster.arr.flatten()  # flatten to make raster 2 to 1-D.
    with pytest.raises(
        ValueError,
        match=r"Dimensionality of input raster array should be larger than 1",
    ):
        RasterMemory(arr, rp)


@pytest.mark.parametrize(
    "nodata, exclude_zero, expected",
    [
        (-9999, True, [(1, 2, 5.0), (2, 1, 1.5), (3, 3, 2.0)]),
        (-9999, False, [(1, 2, 5.0), (1, 3, 0.0), (2, 1, 1.5), (3, 3, 2.0)]),
        (np.nan, True, [(1, 2, 5.0), (2, 1, 1.5), (3, 3, 2.0)]),
    ],
)
def test_to_points(nodata, exclude_zero, expected):
    """Test the conversion of the valid raster pixels to points."""
    resolution = 20
    x_left, y_upper = 1000, 2060
    rp = RasterProperties(
        bounds=[x_left, y_upper - 3 * resolution, x_left + 4 * resolution, y_upper],
        resolution=resolution,
        nodata=nodata,
        epsg=31370,
    )
    arr = np.array(
        [
            [nodata, 5.0, 0.0, np.nan],
            [1.5, nodata, nodata, nodata],
            [nodata, nodata, 2.0, nodata],
        ]
    )

    gdf = RasterMemory(arr, rp).to_points(column="val", exclude_zero=exclude_zero)

    assert gdf.columns.tolist() == ["val", "row", "col", "geometry"]
    assert gdf.crs.to_epsg() == 31370
    assert list(zip(gdf["row"], gdf["col"], gdf["val"])) == expected
    # points are located at the pixel centres (1-based row and col)
    np.testing.assert_allclose(gdf.geometry.x, x_left + (gdf["col"] - 0.5) * resolution)
    np.testing.assert_allclose(
        gdf.geometry.y, y_upper - (gdf["row"] - 0.5) * resolution
    )


def test_to_points_empty():
    """Test the conversion of a raster without valid pixels to points."""
    rp = RasterProperties(
        bounds=[0, 0, 40, 40], resolution=20, nodata=-9999, epsg=31370
    )
    arr = np.array([[-9999.0, 0.0], [0.0, -9999.0]])

    gdf = RasterMemory(arr, rp).to_points()

    assert gdf.empty
    assert gdf.columns.tolist() == ["value", "row", "col", "geometry"]


def test_rasterfile():
    """Test functionalities of RasterFile class."""

    # clip
    rp = RasterProperties([162300, 165760, 167560, 169520], 20, -9999, 31370)
    raster = RasterFile(geodata.rst_example, rp=rp)
    assert raster.arr.shape[0] == 188
    assert raster.arr.shape[1] == 263
    assert raster.file_path == Path("tests/geo/data/example_input_raster.tif")

    # clip with extent outside rasters extent
    rp = RasterProperties([230, 760, 560, 1000], 20, -9999, 31370)
    with pytest.raises(Exception, match=r"Clipped output raster is empty"):
        RasterFile(geodata.rst_example, rp=rp)

    # do not clip
    raster = RasterFile(geodata.rst_example)
    assert raster.arr.shape[0] == 286
    assert raster.arr.shape[1] == 458

    # check for wrong coordinate system
    rp = RasterProperties([162300, 165760, 167560, 169520], 20, -9999, 3395)
    with pytest.raises(
        Exception, match=r"should be same as epsg of input raster properties "
    ):
        RasterFile(geodata.rst_example, rp=rp)


def test_temporalraster():
    """Test functionalities of TemporalRaster class."""

    # load raster
    arr, profile = load_raster(geodata.rst_example)
    rp = RasterProperties.from_rasterio(profile)

    # fail when generate with 2D-array
    with pytest.raises(
        ValueError,
        match=r"Dimensionality of temporal raster array should be equal to 3.",
    ):
        TemporalRaster(arr, rp)

    # fail when number of write outputs is
    arr = np.dstack([arr, arr])
    tr = TemporalRaster(arr, rp)
    tiff_temp1 = tempfile.NamedTemporaryFile(suffix=".tif").name
    with pytest.raises(
        ValueError, match=r"should be equal to number of arrays in the third dimension"
    ):
        tr.write([tiff_temp1])
