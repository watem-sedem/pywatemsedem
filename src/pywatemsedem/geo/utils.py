"""utils.py

This module provides utility functions for geospatial data processing,
including raster and vector data manipulation, rasterization, polygonization,
and statistical analysis of raster data within polygon features.

The functions rely on libraries such as rasterio, geopandas, pyogrio, and subprocess
to perform various geospatial operations. The module also includes decorators for input
validation and type checking to ensure that the functions are used correctly.
"""

# Standard libraries
import atexit
import logging
import random
import shutil
import string
import subprocess
import tempfile
import time
from copy import deepcopy
from functools import lru_cache, wraps
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import pyogrio
import rasterio
import rasterio.shutil
from rasterio.enums import Resampling
from rasterio.features import rasterize, shapes
from rasterio.transform import from_origin
from rasterio.warp import reproject

from pywatemsedem.defaults import (
    SAGA_FLAGS,
    SUFFIXES_RST,
    SUFFIXES_SAGA,
    SUFFIXES_SHP,
    SUFFIXES_TIF,
    SUFFIXES_TXT,
)
from pywatemsedem.geo.rasterproperties import RasterProperties
from pywatemsedem.geo.valid import (
    valid_input,
    valid_linesvector,
    valid_pointvector,
    valid_polygonvector,
    valid_raster,
    valid_rasterlist,
    valid_vector,
)

logger = logging.getLogger(__name__)


@valid_input(dict={"rst_in": valid_raster})
def read_rst_params(rst_in):
    """Read all spatial dimensions of a raster.

    Parameters
    ----------
    rst_in : pathlib.Path or str
        File path to the input raster.

    Returns
    -------
    minmax : list
        A list with the extreme coordinate values (xmin, ymin, xmax and ymax).
    transform : rasterio.transform.Affine
        Transformation as defined in Rasterio.
    cols : int
        The number of columns in the raster.
    rows : int
        The number of rows in the raster.
    """
    with rasterio.open(rst_in) as src:
        cols = src.width
        rows = src.height
        xmin = src.bounds[0]
        ymin = src.bounds[1]
        xmax = src.bounds[2]
        ymax = src.bounds[3]
        transf = src.transform
        minmax = [xmin, ymin, xmax, ymax]
    return minmax, transf, cols, rows


@valid_input(dict={"rst_in": valid_raster})
def read_rasterio_profile(rst_in):
    """Read all spatial dimensions of a raster as a rasterio profile.

    Parameters
    ----------
    rst_in : pathlib.Path
        File path to the input raster.

    Returns
    -------
    profile : dict
        See :func:`pywatemsedem.geo.rasterproperties.RasterProperties.rasterio_profile`.
    """
    with rasterio.open(rst_in) as src:
        profile = src.profile

    return profile


def write_arr_as_rst(arr, rst_out, dtype, profile):
    """Write numpy.ndarray as a raster file.

    Parameters
    ----------
    arr : numpy.ndarray
        2D numpy array to be written as a raster file.
    rst_out : pathlib.Path or str
        File path to the output raster.
    dtype : numpy.dtype
        Data type for the output raster.
    profile : dict
        Rasterio profile. See :class:`rasterio.profiles.Profile`.

    Raises
    ------
    Exception
        If mandatory keys are missing from profile or dimensions don't match.
    TypeError
        If dtype is not valid.
    """
    mandatorykeys = [
        "driver",
        "height",
        "width",
        "crs",
        "transform",
        "count",
        "nodata",
    ]
    for key in mandatorykeys:
        if key not in profile.keys():
            msg = "not all mandatory keys in the profile are given! "
            msg += key
            raise Exception(msg)
    if "compress" not in profile:
        profile["compress"] = "DEFLATE"

    if "dtype" in profile.keys():
        profile.pop("dtype", None)

    if not rasterio.dtypes.check_dtype(dtype):
        msg = f"no valid dtype chosen! {dtype}"
        raise TypeError(msg)

    if arr.shape[1] != profile["width"] or arr.shape[0] != profile["height"]:
        msg = "dimensions of array are not the same of the given profile"
        raise Exception(msg)

    with rasterio.open(rst_out, "w", dtype=dtype, **profile) as dst:
        dst.write(arr, 1)


def check_raster_properties_raster_with_template(path_check, path_template, epsg):
    """Check if extent and resolution of new raster and template raster align.

    Parameters
    ----------
    path_check : pathlib.Path or RasterProperties
        Incoming, new raster.
    path_template : pathlib.Path
        Template raster.
    epsg : int
        EPSG code of the cartographic projection.

    Raises
    ------
    ValueError
        If extent or resolution does not match.
    """
    if isinstance(path_check, Path):
        rp_check = RasterProperties.from_rasterio(
            read_rasterio_profile(path_check), epsg=epsg
        )
    else:
        rp_check = path_check

    rp_template = RasterProperties.from_rasterio(
        read_rasterio_profile(path_template), epsg=epsg
    )
    if rp_check.bounds != rp_template.bounds:
        msg = "Extent of new raster not the same as of template raster"
        raise ValueError(msg)
    elif rp_check.resolution != rp_template.resolution:
        msg = "Resolution of new raster not the same as of template raster"
        raise ValueError(msg)


@valid_input(dict={"rst_in1": valid_raster, "rst_in2": valid_raster})
def grid_difference(rst_in1, rst_in2, rst_out):
    """Make the difference between two grids.

    Parameters
    ----------
    rst_in1 : str
        File path to input raster 1.
    rst_in2 : str
        File path to input raster 2.
    rst_out : str
        File path to output raster.

    Notes
    -----
    Uses the SAGA CLI command "grid_calculus" with the option "3" (difference).
    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "grid_calculus", "3"]
    cmd_args += ["-A", str(rst_in1), "-B", str(rst_in2), "-C", str(rst_out)]

    execute_saga(cmd_args)


@valid_input(dict={"vct": valid_vector})
def get_fields_vct(vct):
    """Get a list of all fields in a shapefile.

    Parameters
    ----------
    vct : str
        File path to shapefile.

    Returns
    -------
    list
        Field names of the shape/vector-file.
    """
    fields = pyogrio.read_info(vct)["fields"]
    return fields


@valid_input(dict={"vct": valid_vector})
def get_geometry_type(vct):
    """Get the geometry type of a shapefile.

    Parameters
    ----------
    vct : str or pathlib.Path
        File path to shapefile.

    Returns
    -------
    str
        Geometry type (see GDAL documentation for all possibilities).
    """
    geom = pyogrio.read_info(vct)["geometry_type"]
    return geom


@valid_input(dict={"tiff_in": valid_raster})
def tiff_to_geopandas_df(tiff_in):
    """Transform a tiff file to a geopandas dataframe.

    Parameters
    ----------
    tiff_in : str or pathlib.Path
        File path of tiff raster file.

    Returns
    -------
    geopandas.GeoDataFrame
        Geopandas representation of tiff raster.
    """
    with rasterio.open(str(tiff_in)) as src:
        image = src.read(1)
        crs = src.profile["profile"]
        results = (
            {"properties": {"values": values}, "geometry": geometry}
            for i, (geometry, values) in enumerate(
                shapes(image, transform=src.profile["transform"])
            )
        )

    geoms = list(results)
    gdf = gpd.GeoDataFrame.from_features(geoms, crs=crs)

    return gdf


def valid_gdal_type(func):
    """Check if input array mask is valid.

    Use this function as a decorator.

    Parameters
    ----------
    func : callable
        Function to wrap.

    Returns
    -------
    callable
        Wrapped function.
    """

    @wraps(func)
    def wrapper(*args, dtype):
        """Execute function after validating GDAL dtype.

        Parameters
        ----------
        *args
            Non keyword arguments.
        dtype : numpy.dtype or str
            Allowed types are "Float32", "Float64", "Int16", "Int32", "Int64".
            "integer" maps to Int16, "float" maps to Float32.
        """
        if dtype == "integer":
            dtype = "Int16"
        if dtype == "float":
            dtype = "Float32"
        implemented_types = ["Float32", "Float64", "Int16", "Int32", "Int64"]
        # check value dtype and if not string
        if dtype in [np.int16, np.int32, np.int64, np.float32, np.float64]:
            try:
                dtype = dtype.__name__
            except AttributeError:
                dtype = dtype.name
        dtype = dtype.capitalize()
        if dtype not in implemented_types:
            raise IOError(
                f"Raster type {dtype} not known for gdal, please select "
                f"{', '.join(implemented_types)}"
            )
        func(*args, dtype)

    return wrapper


@valid_input(dict={"tiff_in": valid_raster})
@valid_gdal_type
def tiff_to_idrisi(tiff_in, rst_out, dtype):
    """Convert a GeoTiff to an Idrisi RST.

    Parameters
    ----------
    tiff_in : pathlib.Path or str
        File path of the input tiff file.
    rst_out : pathlib.Path or str
        File path of the destination rst.
    dtype : str
        Raster type (e.g. "Float32", "Int16", "Int32", "Int64").

    Notes
    -----
    Uses rasterio (GDAL Idrisi "RST" driver) to perform the conversion, so no
    external GDAL command-line tools are required.
    """
    dtype = dtype.capitalize().lower()
    with rasterio.open(tiff_in) as src:
        data = src.read()
        profile = {
            "driver": "RST",
            "width": src.width,
            "height": src.height,
            "count": src.count,
            "dtype": dtype,
            "crs": src.crs,
            "transform": src.transform,
        }
        if src.nodata is not None:
            profile["nodata"] = src.nodata

    with rasterio.open(rst_out, "w", **profile) as dst:
        dst.write(data.astype(dtype))


@valid_input(dict={"rst_in": valid_raster})
def delete_rst(rst_in):
    """Delete a raster dataset.

    Parameters
    ----------
    rst_in : str or pathlib.Path
        File path of the raster dataset to be deleted.

    Notes
    -----
    Uses ``rasterio.shutil.delete`` (GDAL ``GDALDeleteDataset``) so the raster
    and all its sidecar files (e.g. ``.rdc`` for Idrisi ``.rst``) are removed,
    without relying on the ``gdalmanage`` CLI.
    """
    rasterio.shutil.delete(str(rst_in))
    return


@valid_input(dict={"rst_in": valid_raster})
def clip_rst(rst_in, rst_out, cnst, resampling="near"):
    """Clip a raster to a certain bounding box with a given resolution.

    Parameters
    ----------
    rst_in : pathlib.Path or str
        File path to the input raster.
    rst_out : pathlib.Path or str
        File path to the destination raster.
    cnst : dict
        Dictionary with following keys:

        - *epsg* (str): the EPSG-code of the rst_in.
        - *res* (int): resolution.
        - *nodata* (int): nodata flag.
        - *minmax* (list): list with xmin, ymin, xmax, ymax.
    resampling : str, default "near"
        Either "mode" or "near".

    Notes
    -----
    1. This function uses rasterio (GDAL warp bindings) to clip and resample the
       raster onto the target grid, so no external GDAL command-line tools are
       required. The source and target CRS are both set to ``cnst["epsg"]``,
       matching the previous ``gdalwarp -s_srs ... -t_srs ...`` behaviour.
    2. "mode" and "near" have been tested, see
       https://gdal.org/programs/gdalwarp.html#cmdoption-gdalwarp-r.
    """

    rst_in = Path(rst_in)
    rst_out = Path(rst_out)

    logger.info(f"Clipping {rst_in.name}...")

    resampling_methods = {"near": Resampling.nearest, "mode": Resampling.mode}
    if resampling not in resampling_methods:
        raise IOError(
            f"Resampling method '{resampling}' not supported, please select "
            f"{', '.join(resampling_methods)}."
        )

    xmin, ymin, xmax, ymax = cnst["minmax"]
    res = cnst["res"]
    nodata = cnst["nodata"]
    crs = rasterio.crs.CRS.from_string(str(cnst["epsg"]))

    width = int(round((xmax - xmin) / res))
    height = int(round((ymax - ymin) / res))
    dst_transform = from_origin(xmin, ymax, res, res)

    with rasterio.open(rst_in) as src:
        source = src.read()
        destination = np.full((src.count, height, width), nodata, dtype=source.dtype)
        reproject(
            source=source,
            destination=destination,
            src_transform=src.transform,
            src_crs=crs,
            src_nodata=src.nodata,
            dst_transform=dst_transform,
            dst_crs=crs,
            dst_nodata=nodata,
            resampling=resampling_methods[resampling],
        )
        profile = {
            "width": width,
            "height": height,
            "count": src.count,
            "dtype": source.dtype,
            "crs": crs,
            "transform": dst_transform,
            "nodata": nodata,
        }

    with rasterio.open(rst_out, "w", **profile) as dst:
        dst.write(destination)


@valid_input(dict={"vct": valid_vector})
def get_extent_vct(vct):
    """Get the bounding box coordinates of a shapefile.

    Parameters
    ----------
    vct : str or pathlib.Path
        File path of the input shapefile.

    Returns
    -------
    tuple
        xmin, ymin, xmax, ymax.
    """
    extent = pyogrio.read_info(vct)["total_bounds"]
    return extent  # xmin, ymin, xmax, ymax


@valid_input(dict={"lst_rasters": valid_rasterlist, "vct_polygon": valid_vector})
def compute_statistics_rasters_per_polygon_vector(
    lst_rasters,
    vct_polygon,
    vct_out,
    lst_names,
    dict_operators,
    normalize=True,
    ton=False,
):
    """Compute statistics of a raster per polygon feature.

    Parameters
    ----------
    lst_rasters : list
        File path rasters (pathlib.Path).
    vct_polygon : str
        File path to input polygon vector.
    vct_out : str
        File path to output polygon vector.
    lst_names : list
        List of output names in output vector for files in lst_rasters.
    dict_operators : dict
        Operators. For a description of the dictionary of statistics, see
        inputs in :func:`pywatemsedem.geo.utils.grid_statistics`. See example for use.
    normalize : bool, default True
        Normalize with shape area.
    ton : bool, default False
        Use ton.

    Returns
    -------
    geopandas.GeoDataFrame
        GeoDataFrame with computed statistics.

    Notes
    -----
    The desired statistics are inputted after the file reference of the raster, and are
    formatted as a dictionary, e.g.:

    .. code-block:: python

        dict_operators = {"COUNT": True, "SUM": True}

    Examples
    --------
    >>> from pywatemsedem.geo.utils import compute_statistics_rasters_per_polygon_vector
    >>> vct_aho = "AHO.shp"
    >>> vct_out = "statistics_aho.shp"
    >>> rst_sewerin = "sewerin.rst"
    >>> rst_sediexport = "SediExport.rst"
    >>> compute_statistics_rasters_per_polygon_vector(
    ...     [rst_sewerin, rst_sediexport],
    ...     vct_polygon,
    ...     vct_out,
    ...     ["River", "Sewers"],
    ...     {"COUNT": True, "SUM": True},
    ...     ton=True,
    ... )
    """
    grid_statistics(lst_rasters, vct_polygon, vct_out, **dict_operators)

    gdf = gpd.read_file(vct_out)
    rename = {
        f"G{ind + 1:02d}_{op}": name
        for ind, name in enumerate(lst_names)
        for op in dict_operators
    }
    gdf = gdf.rename(columns=rename)
    for col in lst_names:
        gdf.loc[gdf[col].isnull(), col] = 0
        if ton:
            gdf[col] = gdf[col] / 1000.0
        if normalize:
            gdf[col + "_ha"] = gdf[col] * 100**2 / (gdf.area)

    gdf.to_file(vct_out, spatial_index="YES")

    return gdf


@valid_input(dict={"rst_in": valid_raster})
def rst_to_vct_points(rst_in, vct_out):
    """Convert all non-nodata values in a raster to a vector point file.

    Parameters
    ----------
    rst_in : str or pathlib.Path
        File path of the raster file that should be converted to a shapefile.
    vct_out : pathlib.Path
        File path of the destination vector.
    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "shapes_grid", "3"]
    cmd_args += ["-GRIDS", str(rst_in)]
    cmd_args += ["-POINTS", str(vct_out)]
    execute_saga(cmd_args)


@valid_input(dict={"vct_in": valid_vector})
def vct_to_rst_value_gdal(
    vct_in, rst_out, raster_properties, nodata=-9999, alltouched=True, dtype=None
):
    """Rasterize a shapefile as data/no-data.

    Parameters
    ----------
    vct_in : str or pathlib.Path
        File path of the shapefile to be rasterized.
    rst_out : pathlib.Path
        File path of the destination rst.
    raster_properties : dict
        Dictionary with following keys:

        - *res* (int): resolution.
        - *nodata* (int): nodata flag.
        - *minmax* (list): list with xmin, ymin, xmax, ymax.
    nodata : int, default -9999
        Nodata value.
    alltouched : bool, default True
        Enables the ALL_TOUCHED rasterization option so that all pixels
        touched by lines or polygons will be updated.
    dtype : str, default None
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32.

    Notes
    -----
    Uses ``rasterio.features.rasterize`` to burn the value ``1`` for every
    feature onto a grid initialised to ``0`` (with ``nodata`` stored as band
    metadata), matching the former ``gdal_rasterize`` behaviour without relying
    on the CLI. The ``all_touched`` option mirrors ``gdal_rasterize -at``.
    """
    dtype_map = {"integer": "int16", "float": "float32"}
    out_dtype = dtype_map.get(dtype, "float64")

    xmin, ymin, xmax, ymax = raster_properties["minmax"]
    res = raster_properties["res"]
    width = int(round((xmax - xmin) / res))
    height = int(round((ymax - ymin) / res))
    transform = from_origin(xmin, ymax, res, res)

    gdf = gpd.read_file(vct_in)
    geometries = [(geom, 1) for geom in gdf.geometry if geom is not None]
    if geometries:
        arr = rasterize(
            geometries,
            out_shape=(height, width),
            transform=transform,
            fill=0,
            all_touched=alltouched,
            dtype=out_dtype,
        )
    else:
        arr = np.zeros((height, width), dtype=out_dtype)

    profile = {
        "width": width,
        "height": height,
        "count": 1,
        "dtype": out_dtype,
        "crs": gdf.crs,
        "transform": transform,
        "nodata": nodata,
    }
    with rasterio.open(rst_out, "w", **profile) as dst:
        dst.write(arr, 1)


@valid_input(dict={"vct_in": valid_vector})
def vct_to_rst_value_saga(
    vct_in, rst_out, raster_properties, alltouched=True, dtype=None
):
    """Rasterize a shapefile as data/no-data.

    Parameters
    ----------
    vct_in : str or pathlib.Path
        File path of the shapefile to be rasterized.
    rst_out : pathlib.Path
        File path of the destination rst.
    raster_properties : dict
        Dictionary with following keys:

        - *res* (int): resolution.
        - *nodata* (int): nodata flag.
        - *minmax* (list): list with xmin, ymin, xmax, ymax.
    alltouched : bool, default True
        Enables the ALL_TOUCHED rasterization option so that all pixels
        touched by lines or polygons will be updated.
    dtype : str, default None
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32.

    Notes
    -----
    Uses and relies on saga_cmd CLI.
    """

    cmd_args = ["saga_cmd", SAGA_FLAGS, "grid_gridding", "0"]
    cmd_args += ["-INPUT", str(vct_in)]
    cmd_args += ["-OUTPUT", "0"]

    if alltouched:
        cmd_args += ["-LINE_TYPE", "1"]
        cmd_args += ["-POLY_TYPE", "1"]
    else:
        cmd_args += ["-LINE_TYPE", "0"]
        cmd_args += ["-POLY_TYPE", "0"]

    grid_type = None
    if dtype == "integer":
        grid_type = "4"  # "signed 2 byte integer"
    elif dtype == "float":
        grid_type = "9"  # "4 byte floating point number"

    if grid_type:
        cmd_args += ["-GRID_TYPE", grid_type, "-TARGET_DEFINITION", "0"]
    cmd_args += ["-TARGET_USER_SIZE", str(raster_properties["res"])]
    cmd_args += ["-TARGET_USER_XMIN", str(raster_properties["minmax"][0])]
    cmd_args += ["-TARGET_USER_XMAX", str(raster_properties["minmax"][2])]
    cmd_args += ["-TARGET_USER_YMIN", str(raster_properties["minmax"][1])]
    cmd_args += ["-TARGET_USER_YMAX", str(raster_properties["minmax"][3])]
    cmd_args += ["-TARGET_USER_COLS", str(raster_properties["ncols"])]
    cmd_args += ["-TARGET_USER_ROWS", str(raster_properties["nrows"])]
    cmd_args += ["-TARGET_USER_FITS", "1"]
    cmd_args += ["-GRID", str(rst_out)]
    execute_saga(cmd_args)


@valid_input(dict={"vct_in": valid_vector})
def vct_to_rst_value(
    vct_in,
    rst_out,
    raster_properties,
    alltouched=True,
    dtype=None,
    gdal=True,
):
    """Rasterize a shapefile by a given constant value.

    Parameters
    ----------
    vct_in : str or pathlib.Path
        File path of the shapefile to be rasterized.
    rst_out : pathlib.Path
        File path of the destination rst.
    raster_properties : dict
        Dictionary with following keys:

        - *res* (int): resolution.
        - *nodata* (int): nodata flag.
        - *minmax* (list): list with xmin, ymin, xmax, ymax.
    alltouched : bool, default True
        Enables the ALL_TOUCHED rasterization option so that all pixels
        touched by lines or polygons will be updated.
    dtype : str, default None
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32.
    gdal : bool, default True
        Rasterize using gdal_rasterize (True) or via saga CLI (False).
    """

    if gdal:
        vct_to_rst_value_gdal(
            vct_in,
            rst_out,
            raster_properties,
            nodata=-9999,
            alltouched=alltouched,
            dtype=dtype,
        )
    else:
        vct_to_rst_value_saga(
            vct_in,
            rst_out,
            raster_properties,
            alltouched=alltouched,
            dtype=dtype,
        )


@valid_input(dict={"rst_in": valid_raster})
def raster_to_polygon(rst_in, vct_out):
    """Polygonize a raster.

    This function converts raster cells to polygons.

    Parameters
    ----------
    rst_in : str or pathlib.Path
        File path of the input raster.
    vct_out : str or pathlib.Path
        File path of the destination shapefile.

    Notes
    -----
    Uses and relies on saga_cmd CLI shapes_grid -6.
    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "shapes_grid", "6", "-GRID", str(rst_in)]
    cmd_args += ["-POLYGONS", str(vct_out), "-CLASS_ALL", "1", "-SPLIT", "0"]
    execute_saga(cmd_args)


@valid_input(dict={"vct_line": valid_linesvector, "rst_template": valid_raster})
def lines_to_direction(vct_line, rst_out, rst_template):
    """Convert line features to a direction raster.

    This function converts the direction of line features to a raster. See the
    :ref:`docs of WaTEM/SEDEM for more information <watemsedem:routingmap>` about this
    raster.

    Parameters
    ----------
    vct_line : str or pathlib.Path
        File path to the input line shapefile.
    rst_out : pathlib.Path
        File path to the output raster.
    rst_template : str or pathlib.Path
        File path to a template raster.

    Notes
    -----
    Uses and relies on saga_cmd CLI.
    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "line_direction", "0"]
    cmd_args += [
        "-INPUT",
        str(vct_line),
        "-TARGET_DEFINITION",
        "1",
        "-TARGET_TEMPLATE",
        str(rst_template),
    ]
    cmd_args += ["-GRID", str(rst_out), "-ORDER_FIELD", "sort_order"]

    execute_saga(cmd_args)

    rst_out = rst_out.parent / (rst_out.stem + ".sdat")

    arr, profile = load_raster(rst_out)
    profile["compress"] = "DEFLATE"
    profile["nodata"] = 0
    arr += 1
    arr = np.where(arr == 256, 0, arr).astype("int16")
    write_arr_as_rst(arr, rst_out, np.int16, profile)
    return


@valid_input(dict={"vct_in": valid_vector})
def vct_to_rst_field(
    vct_in, rst_out, Cnst, field=None, alltouched=True, dtype="Float64"
):
    """Rasterize a shapefile by a given attribute field.

    Parameters
    ----------
    vct_in : str or pathlib.Path
        File path of the shapefile to be rasterized.
    rst_out : pathlib.Path
        File path of the destination rst.
    Cnst : dict
        Dictionary with following keys:

        - *res* (int): resolution.
        - *nodata* (int): nodata flag.
        - *minmax* (list): list with xmin, ymin, xmax, ymax.
    field : str, default None
        The field of the shapefile containing the values for the raster.
    alltouched : bool, default True
        Enables the ALL_TOUCHED rasterization option so that all pixels
        touched by lines or polygons will be updated.
    dtype : str, default "Float64"
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32.

    Notes
    -----
    Uses ``rasterio.features.rasterize`` to burn the ``field`` value of every
    feature onto a grid initialised to ``0`` (with ``nodata`` stored as band
    metadata), matching the former ``gdal_rasterize`` behaviour without relying
    on the CLI. The ``all_touched`` option mirrors ``gdal_rasterize -at``.
    """
    # if rst_out.exists():
    #    delete_rst(rst_out)

    if isinstance(rst_out, str):
        rst_out = Path(rst_out).parent / (Path(rst_out).stem + ".tif")
    elif isinstance(rst_out, Path):
        rst_out = rst_out.parent / (rst_out.stem + ".tif")
    else:
        msg = (
            f"'outrst' is of type {type(rst_out)}, "
            f"can not be converted to Pathlib Path"
        )
        raise TypeError(msg)

    if isinstance(vct_in, str):
        vct_in = Path(vct_in).parent / (Path(vct_in).stem + ".shp")
    elif isinstance(vct_in, Path):
        vct_in = vct_in.parent / (vct_in.stem + ".shp")
    else:
        msg = (
            f"'inshp' is of type {type(vct_in)}, "
            f"can not be converted to Pathlib Path"
        )
        raise TypeError(msg)

    gdal_to_numpy = {
        "Byte": "uint8",
        "Int16": "int16",
        "UInt16": "uint16",
        "Int32": "int32",
        "UInt32": "uint32",
        "Float32": "float32",
        "Float64": "float64",
    }
    out_dtype = gdal_to_numpy.get(dtype, str(dtype).lower())

    nodata = Cnst["nodata"]
    xmin, ymin, xmax, ymax = Cnst["minmax"]
    res = Cnst["res"]
    width = int(round((xmax - xmin) / res))
    height = int(round((ymax - ymin) / res))
    transform = from_origin(xmin, ymax, res, res)

    gdf = gpd.read_file(vct_in)
    if field is not None:
        geometries = [
            (geom, value)
            for geom, value in zip(gdf.geometry, gdf[field])
            if geom is not None
        ]
    else:
        geometries = [(geom, 1) for geom in gdf.geometry if geom is not None]

    if geometries:
        arr = rasterize(
            geometries,
            out_shape=(height, width),
            transform=transform,
            fill=0,
            all_touched=alltouched,
            dtype=out_dtype,
        )
    else:
        arr = np.zeros((height, width), dtype=out_dtype)

    profile = {
        "width": width,
        "height": height,
        "count": 1,
        "dtype": out_dtype,
        "crs": gdf.crs,
        "transform": transform,
        "nodata": nodata,
    }
    with rasterio.open(rst_out, "w", **profile) as dst:
        dst.write(arr, 1)


def execute_saga(cmd_args):
    """Run saga executable and catch non-informative error.

    This function catches saga error command and ignores 'corrupted size vs. prev_size
    in fastbins' error in case output runs from saga are okay.

    Parameters
    ----------
    cmd_args : list
        Saga command.

    Raises
    ------
    IOError
        If command is not a saga command.
    """
    if "saga_cmd" not in cmd_args:
        msg = f"{' '.join(cmd_args)} is not a saga command."
        raise IOError(msg)
    try:
        subprocess.check_output(cmd_args, stderr=subprocess.STDOUT)
    except subprocess.CalledProcessError as e:
        if ("corrupted size vs. prev_size in fastbins" in e.output.decode()) & (
            "okay" in e.output.decode()
        ):
            pass
        else:
            print(e.output.decode())


@valid_input(dict={"vct_point": valid_pointvector, "rst_template": valid_raster})
def points_to_raster(vct_point, rst_out, rst_template, field, dtype):
    """Convert a point shapefile to a raster.

    Parameters
    ----------
    vct_point : str or pathlib.Path
        File path of input point shapefile.
    rst_out : str or pathlib.Path
        File path of output rasterfile.
    rst_template : str or pathlib.Path
        File path to a template raster.
    field : str
        The field of the shapefile containing the values for the raster.
    dtype : str
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32.

    Notes
    -----
    Uses and relies on saga_cmd CLI.
    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "grid_gridding", "0"]
    cmd_args += ["-INPUT", str(vct_point), "-FIELD", str(field)]
    cmd_args += ["-OUTPUT", "2"]
    grid_type = None
    if dtype == "integer":
        grid_type = "4"  # "signed 2 byte integer"
    elif dtype == "float":
        grid_type = "9"  # "4 byte floating point number"

    if grid_type:
        cmd_args += ["-GRID_TYPE", grid_type]
    cmd_args += ["-TARGET_DEFINITION", "1"]
    cmd_args += ["-TARGET_TEMPLATE", str(rst_template), "-GRID", str(rst_out)]
    execute_saga(cmd_args)


@valid_input(dict={"vct_polygon": valid_polygonvector, "rst_template": valid_raster})
def polygons_to_raster(vct_polygon, rst_out, rst_template, field, dtype):
    """Converts a polygon shapefile to a raster

    Parameters
    ----------
    vct_polygon: str or pathlib.Path
        File path of input polygon shapefile
    rst_out: str or pathlib.Path
        File path of output rasterfile
    rst_template: str or pathlib.Path
        File path to a template raster
    field: str
        The field of the shapefile containing the values for the raster
    dtype: str, default None
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32...

    Note
    -----
    Uses and relies on saga_cmd CLI

    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "grid_gridding", "0"]
    cmd_args += ["-INPUT", str(vct_polygon), "-FIELD", str(field)]
    cmd_args += ["-OUTPUT", "2", "-POLY_TYPE", "1"]
    grid_type = None
    if dtype == "integer":
        grid_type = "4"  # "signed 2 byte integer"
    elif dtype == "float":
        grid_type = "9"  # "4 byte floating point number"

    if grid_type:
        cmd_args += ["-GRID_TYPE", grid_type, "-TARGET_DEFINITION", "1"]
    cmd_args += ["-TARGET_TEMPLATE", str(rst_template), "-GRID", str(rst_out)]
    execute_saga(cmd_args)


@valid_input(dict={"vct_line": valid_linesvector, "rst_template": valid_raster})
def lines_to_raster(vct_line, rst_out, rst_template, field, dtype):
    """Converts a line shapefile to a raster

    Parameters
    ----------
    vct_line: str or pathlib.Path
        File path of input line shapefile
    rst_out: str or pathlib.Path
        File path of output rasterfile
    rst_template: str or pathlib.Path
        File path to a template raster
    field: str
        The field of the shapefile containing the values for the raster
    dtype: str, default None
        Data type of the values, e.g. Byte/Int16/UInt16/UInt32/Int32/Float32...

    Note
    -----
    Uses and relies on saga_cmd CLI

    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "grid_gridding", "0"]
    cmd_args += ["-INPUT", str(vct_line), "-FIELD", str(field)]
    cmd_args += ["-OUTPUT", "2", "-LINE_TYPE", "1"]
    grid_type = None
    if dtype == "integer":
        grid_type = "4"  # "signed 2 byte integer"
    elif dtype == "float":
        grid_type = "9"  # "4 byte floating point number"

    if grid_type:
        cmd_args += ["-GRID_TYPE", grid_type, "-TARGET_DEFINITION", "1"]
    cmd_args += ["-TARGET_TEMPLATE", str(rst_template), "-GRID", str(rst_out)]
    try:
        execute_subprocess(cmd_args)
    except OSError as e:
        if "corrupted size vs. prev_size in fastbins" in str(e):
            try:

                rasterio.open(rst_out.with_suffix(".sdat"))
            except rasterio.errors.RasterioIOError:
                raise IOError(e)


@valid_input(dict={"rst": valid_raster})
def load_raster(rst, return_bounds=False):
    """read raster with rasterio as a numpy array.

    Parameters
    ----------
    rst: str or pathlib.Path
        File path of the file, .rst arr.
    return_bounds: bool, default False
        Flag to indicate whether the bounds of the arr should be returned.

    Returns
    -------
    arr: numpy.ndarray
        Array format of raster file.
    profile: rasterio.profiles
        See :class:`rasterio.profiles.Profile`
    bounds: list
        List of bounds (xmin,ymin,xmax,ymax) if return_bounds is True
    """
    # load
    try:
        with rasterio.open(rst) as src:
            arr = src.read()[0]
            profile = src.profile
            if return_bounds:
                bounds = src.bounds
    except rasterio.errors.RasterioIOError as e:
        logger.error(e)
        msg = f"could not open {rst}"
        raise Exception(msg)
    if return_bounds:
        return arr, profile, bounds
    else:
        return arr, profile


def raster_array_to_pandas_dataframe(arr_raster, profile):
    """Convert a raster array to a pandas dataframe.

    Parameters
    ----------
    arr_raster: numpy.ndarray
        Array raster format
    profile: rasterio.profiles
        See :class:`rasterio.profiles.Profile`

    Returns
    -------
    df: pandas.DataFrame
        A pandas format of the array raster with

        - *row* (int): the row id
        - *col* (int): the column id
        - *val* (float): the value
    """
    nrows = profile["height"]
    ncols = profile["width"]
    # convert to list
    arr = np.empty([nrows * ncols, 3], dtype=np.float32)
    arr[:, 0] = arr_raster.flatten()
    arr[:, 2] = np.tile(np.arange(1, ncols + 1, 1), nrows)
    arr[:, 1] = np.repeat(np.arange(1, nrows + 1, 1), ncols)
    df = pd.DataFrame(arr, columns=["val", "row", "col"])

    return df


def raster_dataframe_to_arr(df, profile, col, dtype):
    """Convert a pandas dataframe column to an array

    Parameters
    ----------
    df: pandas.DataFrame
        A pandas format of the array raster with

        - *row* (int): the row id
        - *col* (int): the column id
        - *val* (float): the value

    profile: rasterio.profiles
        See :class:`rasterio.profiles.Profile`
    col: str
        Column name to convert to raster
    dtype: numpy.dtype

    Returns
    -------
    arr: numpy.ndarray
        Array of dataframe columns 'val'
    """
    nrows = profile["height"]
    ncols = profile["width"]
    if col in df.columns:
        df[col] = deepcopy(df[col]).astype(dtype)
    else:
        raise ValueError(f"{col} not in list of raster")
    df = df.sort_values(["row", "col"])
    arr = np.reshape(df[col].values, (nrows, ncols))
    return arr


@valid_input(dict={"vct_a": valid_vector, "vct_b": valid_vector})
def saga_intersection(vct_a, vct_b, vct_intersect):
    """Calculate the intersection between two shapefiles

    Parameters
    ----------
    vct_a: str or pathlib.Path
        File path of input shapefile 1
    vct_b: str or pathlib.Path
        File path of input shapefile 2
    vct_intersect: str or pathlib.Path
        File path of the calculated intersection shapefile

    Note
    -----
    Uses and relies on saga_cmd CLI

    """

    cmd_args = ["saga_cmd", SAGA_FLAGS, "shapes_polygons", "14"]
    cmd_args += ["-A", str(vct_a)]
    cmd_args += ["-B", str(vct_b)]
    cmd_args += ["-RESULT", str(vct_intersect)]

    execute_saga(cmd_args)


@valid_input(dict={"lst_rst": valid_rasterlist, "vct_in": valid_polygonvector})
def grid_statistics(
    lst_rst,
    vct_in,
    vct_out,
    naming=0,
    COUNT=False,
    MIN=False,
    MAX=False,
    RANGES=False,
    SUM=True,
    MEAN=False,
):
    """Calculate zonal statistics for a raster based on polygons

    Parameters
    ----------
    lst_rst: list
        File paths (str or pathlib.Path) of the input rasters
    vct_in: str or pathlib.Path
        File path of the input polygon shapefile
    vct_out: str or pathlib.Path
        File path of the output shapefile with the raster statistics
    naming: int, default 0
        1: grid name (note: esrsi shapes ar capped on 10 characters)
        0: grid id
    COUNT: bool, default False
        Count the raster cells within every polygon
    MIN: bool, default False
        Calculate the minimum value within every polygon
    MAX: bool, default False
        Calculate the maximum value within every polygon
    RANGES: bool, default False
        Calculate the range within every polygon
    SUM: bool, default False
        Calculate the sum of all pixel values within every polygon
    MEAN: bool, default False
        Calculate the mean of all pixel values within every polygon

    Note
    -----
    Uses and relies on saga_cmd CLI

    """
    cmd_args = ["saga_cmd", SAGA_FLAGS, "shapes_grid", "2"]
    cmd_args += ["-GRIDS", ";".join([str(i) for i in lst_rst])]
    cmd_args += ["-NAMING", str(naming)]
    cmd_args += ["-POLYGONS", str(vct_in)]
    cmd_args += ["-RESULT", str(vct_out)]
    a = ["-COUNT", "-MIN", "-MAX", "-RANGE", "-SUM", "-MEAN"]
    for j, opt in enumerate([COUNT, MIN, MAX, RANGES, SUM, MEAN]):
        cmd_args += [a[j]]
        if opt:
            cmd_args += ["1"]
        else:
            cmd_args += ["0"]

    cmd_args += ["-VAR", "0", "-STDDEV", "0"]
    execute_saga(cmd_args)


@valid_input(dict={"rst_in": valid_raster})
def set_no_data_rst(
    rst_in, rst_out, arr_bindomain, profile, dtype=None, nodata_val=-9999
):
    """Set all pixels of a raster outside the model domain equal to NoData

    Parameters
    ----------
    rst_in: str
        File path of input raster to set no data values
    rst_out: str
        File path of output raster with no data values
    arr_bindomain: numpy.ndarray
        Array used to define domain nodata. In domain is equal to one,
        outside domain is equal to zero.
    profile: rasterio.profiles
        See :class:`rasterio.profiles.Profile`
    dtype: numpy.dtype, default None
        e.g. np.float64, np.float32, ...
    nodata_val: int, default -9999
        Standard value for nodata
    """

    profile["nodata"] = nodata_val

    arr_out, _ = load_raster(rst_in)
    arr_out[arr_bindomain == 0] = profile["nodata"]

    arr_out, profile = set_dtype_arr_rst(arr_out, profile, dtype=dtype)

    write_arr_as_rst(arr_out, rst_out, arr_out.dtype, profile)


def valid_mask(func):
    """Check if your input array mask is valid. Use as decorator"""

    @wraps(func)
    def wrapper(arr, arr_mask, nodata):
        """Wrapper function

        Parameters
        ----------
        arr:
            See :func:`pywatemsedem.geo.rasters.AbstractRaster.mask`
        arr_mask:
            See :func:`pywatemsedem.geo.rasters.AbstractRaster.mask`
        nodata:
            See :func:`pywatemsedem.geo.rasters.AbstractRaster.mask`
        """
        # check values mask
        un_mask = np.unique(arr_mask)
        if set(un_mask) != set([1, 0]):
            msg = (
                f"Mask array should have values 1 (no mask) and 0 (mask)"
                f"(mask) values, instead of {un_mask}."
            )
            raise ValueError(msg)

        # check if size input array is equal to mask array
        if arr.size != arr_mask.size:
            msg = "Mask array has different size from input array"
            raise IOError(msg)

        # check if input array is not empty after masking
        cond = np.all(arr[arr_mask == 1] == nodata) or arr[arr_mask == 1].size == 0

        if cond:
            msg = (
                "Array after masking has only nodata values/is empty. Please check "
                "your mask/input array."
            )
            raise ValueError(msg)

        return func(arr, arr_mask, nodata)

    return wrapper


@valid_mask
def set_no_data_arr(arr, arr_mask, nodata):
    """Set no data to values to raster array outside mask.

    Parameters
    ----------
    arr: numpy.ndarray
        To mask array
    arr_mask: numpy.ndarray
        Mask array
    nodata: float
        The no data value to set in input array
    """
    arr = np.where(arr_mask == 1, arr, nodata)
    return arr


def set_dtype_arr_rst(arr, profile, dtype=None):
    """Set dtype for a numpy array and update the raster profile

    Parameters
    ----------
    arr: numpy.ndarray
        arr of a raster for which dtype has to be changed
    profile: rasterio.profiles
        See :class:`rasterio.profiles.Profile`
    dtype: numpy.dtype, default None
        e.g. np.float64, np.float32, ..

    Returns
    -------
    arr: numpy.ndarray
        dtype-updated arr of a raster for which dtype has to be changed
    profile: rasterio.profiles
        See :class:`rasterio.profiles.Profile` with update dtype geo medata information
    """
    if dtype is not None:
        arr = arr.astype(dtype)
        profile["dtype"] = dtype

    return arr, profile


def get_mask_template(modelinputfolder, catchmentname, rst_template=None):
    """Get a binary raster from template raster (P-factor)

    Parameters
    ----------
    modelinputfolder: str or pathlib.Path
        File path to the modelinputfolder of WaTEM/SEDEM
    catchmentname: str
        Catchment name
    rst_template: str or pathlib.Path, default None
        Path to a template file that can be used as template for geodata and bin mask

    Returns
    -------
    arr_bindomain: numpy.ndarray
        In domain is equal to one, outside domain is equal to zero.
    """

    if rst_template is None:
        rst_template = Path(modelinputfolder) / "pfactor.rst"
    try:
        src = rasterio.open(rst_template)
    except IOError:
        msg = (
            f"Templatefile '{rst_template}' not known for getting spatial metadata"
            f" 'rstparams' and 'rasterprofile'."
        )
        raise IOError(msg)
    # get bin_arr
    arr_bindomain = src.read()[0]
    arr_bindomain[arr_bindomain != src.profile["nodata"]] = 1
    arr_bindomain[arr_bindomain == src.profile["nodata"]] = 0

    return arr_bindomain


def any_equal_element_in_vector(geoseries_left, geoseries_right):
    """Check if there are equal vectors in the left and right geoseries

    Parameters
    ----------
    geoseries_left: geopandas.GeoSeries
    geoseries_right: geopandas.GeoSeries

    Return
    ------
    bool
        Line strings present in left and right geoseries
    """
    for x in geoseries_left:
        n = np.sum(geoseries_right.geom_equals(x))
        if n > 0:
            return True
    return False


@valid_input(dict={"rst_in": valid_raster})
def check_spatial_resolution_rst(rst_in, resolution, precision=0.01):
    """Check if the resolution of a tiff raster is equal to a defined one

    Parameters
    ----------
    rst_in: str or pathlib.Path
        File path of input raster
    resolution: int
        Resolution to compare with
    precision: float, default 0.01
        Precision to check resolution

    Returns
    -------
    cond: bool
        Equal/non-equal (True/False)
    """
    cond = True
    with rasterio.open(str(rst_in)) as src:
        res_tif = src.profile["transform"][0]
        if int(res_tif * 1 / precision) != int(resolution * 1 / precision):
            cond = False
    return cond


def estimate_width_of_polygon(
    arr_polygon_perimeter, arr_polygon_area, nan_value=np.nan
):
    """
    Estimate the width of a polygon with the length and area of the polygon
    see also
    https://gis.stackexchange.com/questions/20279/calculating-average-width-of-polygon/

    Parameters
    ----------
    arr_polygon_perimeter: numpy.ndarray or pandas.Series
        1D array holding in each row the perimeter of each polygon
    arr_polygon_area: numpy.ndarray or pandas.Series
        1D array holding in each row the area of each polygon
    nan_value: float
        The value to fill in for nan_values

    Returns
    -------
    arr_est_polygon_width: numpy.ndarray or pandas.Series
        1D array holding in each row the estimated width

    Note
    -----

    1. The width is only estimated for polygons which approximate a cuboid
    2. The width is estimated by

    .. math::

        B_gr =  1/4 [A-√(B-C)]
            1/4 [P_{poly}-√(〖P_{poly}〗^2-16A_{poly} )]

    with

    - :math:`P_{poly}` = perimeter of polygon
    - :math:`A_{poly}` = area of polygon

    See Also
    --------
    check_cuboid_condition

    """
    condition = check_cuboid_condition(arr_polygon_perimeter, arr_polygon_area)

    arr_est_polygon_width = np.ones(condition.shape) * nan_value

    arr_est_polygon_width[condition] = (
        arr_polygon_perimeter[condition]
        - np.sqrt(
            (arr_polygon_perimeter[condition] ** 2) - (16 * arr_polygon_area[condition])
        )
    ) / 4

    return arr_est_polygon_width


def check_cuboid_condition(arr_polygon_perimeter, arr_polygon_area):
    """Check if a shape can be classified as a cuboid

    Parameters
    ----------
    arr_polygon_perimeter: numpy.ndarray or pandas.Series
        1D array holding in each row the perimeter of each polygon
    arr_polygon_area: numpy.ndarray or pandas.Series
        1D array holding in each row the area of each polygon

    Returns
    -------
    condition: numpy.ndarray or pandas.Series
        1D array holding True/False if cuboid

    See Also
    --------
    estimate_width_of_polygon

    """
    condition = arr_polygon_perimeter**2 > 16 * arr_polygon_area

    return condition


def execute_subprocess(cmd_args):
    """Run a command line tool

    Logs error with command output and error

    Parameters
    ----------
    cmd_args: list
        list with all argmunts that must be given to the console

    Returns
    -------
    Returns True if function call is successfull.
    """
    try:
        logger.debug(cmd_args)
        subprocess.run(cmd_args, check=True, capture_output=True)
    except subprocess.CalledProcessError as e:
        logger.error(e.stdout.decode())
        logger.error(e.stderr.decode())
        raise OSError(
            f"Could not run '{cmd_args}', returning '{e.stderr.decode()}'-error"
        )

    return True


@valid_input(dict={"valid_catchment": valid_polygonvector})
def define_extent_from_vct(
    vct_catchment, resolution, nodata, epsg, bounds=None, buffer=100
):
    """Read the extent of the catchment

    Parameters
    ----------
    vct_catchment: str or pathlib.Path
        File path of the vector shapefile
    bounds: list, default None
        if None, bounds are determined from
        The **first** entry is **x_left**, the **second** entry is **y_lower**,
        the **third** entry is **x_right** and the **fourth** entry is **y_upper**
        [x_left, y_lower, x_right, y_upper].
    resolution: int
        Spatial resolution
    epsg: int
        EPSG code should be a numeric value, see https://epsg.io/.
    Returns
    -------
    rp: RasterProperties see :class:`pywatemsedem.geo.rasterproperties.RasterProperties`

    """
    # Get spatial extent of catchment.
    extent = get_extent_vct(vct_catchment)

    minmax = [
        round(extent[0]) - buffer,
        round(extent[1]) - buffer,
        round(extent[2]) + buffer,
        round(extent[3]) + buffer,
    ]

    if bounds is not None:
        for i in range(4):
            if i < 2:  # xmin en ymin
                rest = (minmax[i] - bounds[i]) % resolution
                if rest != 0:
                    minmax[i] = minmax[i] - rest
            else:  # xmax en ymax
                rest = (minmax[i] - bounds[i - 2]) % resolution
                if rest != 0:
                    minmax[i] = minmax[i] - rest + resolution

    rp = RasterProperties(minmax, resolution, nodata, epsg)

    return rp


@lru_cache(maxsize=None)
def get_temporary_directory():
    """Get the temporary directory of the current Python session

    The directory is created in the temporary folder of the system the first time this
    function is called, and removed when Python exits.

    Returns
    -------
    pathlib.Path
    """
    directory = Path(tempfile.mkdtemp(prefix="pywatemsedem_"))
    atexit.register(shutil.rmtree, directory, ignore_errors=True)

    return directory


def create_filename(suffix, directory=None):
    """Create temporary filename in a dedicated directory

    Create directory if it does not exist

    Only filenames are generated, not the files

    Parameters
    ----------
    suffix: str
    directory: pathlib.Path, default None
        If None, the temporary directory of the current Python session is used, see
        :func:`pywatemsedem.geo.utils.get_temporary_directory`.

    Returns
    -------
    pathlib.Path
    """
    if directory is None:
        directory = get_temporary_directory()
    directory.mkdir(exist_ok=True)
    timestamp = int(time.time())
    chars = string.ascii_letters + string.digits
    random_part = "".join(random.choices(chars, k=6))
    fname = Path(directory) / f"tempfile_{timestamp}_{random_part}_pywatemsedem{suffix}"

    return fname


def clean_up_tempfiles(temporary_file, file_format):
    """Clean up extra generated tempfiles

    This function can be used to clean-up extra files (for example auxilary files)
    generated during a write of raster or vector file.

    Parameters
    ----------
    temporary_file: pathlib.Path | str

    file_format: {"tiff","shp","rst","txt"}
            format of the temporary files
    """
    if type(temporary_file) is str:
        temporary_file = Path(temporary_file)
    elif type(temporary_file) is tempfile._TemporaryFileWrapper:
        temporary_file.close()
        temporary_file = Path(temporary_file.name)
    if file_format == "tiff":
        check_suffix = SUFFIXES_TIF
    elif file_format == "rst":
        check_suffix = SUFFIXES_RST
    elif file_format == "shp":
        check_suffix = SUFFIXES_SHP
    elif file_format == "txt":
        check_suffix = SUFFIXES_TXT
    elif file_format == "saga":
        check_suffix = SUFFIXES_SAGA
    else:
        msg = f"File format '{file_format}' not implemented, cannot execute."
        raise NotImplementedError(msg)
    for suffix in check_suffix:
        filename = temporary_file.with_suffix(suffix)
        if filename.exists():
            filename.unlink()


def generate_vct_mask_from_raster_mask(rst_catchment, vct_catchment, resolution):
    """
    Generate a catchment fileshape from a raster file

    Parameters
    ----------
    rst_catchment: str or pathlib.Path
        Input raster format of the catchment (can be any type that can be read by
        rasterio)

    vct_catchment: str or pathlib.Path
        output shapefile format of the catchment

    resolution: int
        resolution of the model run
    """
    condition = check_spatial_resolution_rst(rst_catchment, resolution)
    if not condition:
        msg = (
            f"Defined resolution '{resolution}' is not the same as resolution "
            f"catchment raster '{rst_catchment}'. Aborting run."
        )
        raise IOError(msg)
    # gdf_catchment = tiff_to_geopandas_df(rst_catchment, crs)
    raster_to_polygon(rst_catchment, vct_catchment)
    gdf_catchment = gpd.read_file(vct_catchment)
    gdf_catchment = process_mask_shape_from_raster_file(gdf_catchment)
    gdf_catchment.to_file(Path(vct_catchment), spatial_index="YES")


def process_mask_shape_from_raster_file(gdf_catchment, catchment_value=1):
    """
    Process the geopandas shape format of the input raster

    Parameters
    ----------
    gdf_catchment: geopandas.GeoDataFrame
        dataframe holding the mask , possible in multiple polygons (rows)
    catchment_value: int, default 1
        value that is used to define catchment

    Returns
    -------
    gdf_catchment: geopandas.GeoDataFrame
        dissolved dataframe holding mask, in one polygon (row)
    """
    gdf_catchment = gdf_catchment[gdf_catchment["VALUE"] == catchment_value]
    gdf_catchment = gdf_catchment.dissolve(by="VALUE")

    return gdf_catchment


def mask_array_with_val(arr, mask, mask_val):
    """Mask an array using a mask array.

    Parameters
    ----------
    arr : numpy.ndarray
        Array of which values are masked.
    mask : numpy.ndarray
        Masking array with same dimensions as arr.
    mask_val : float or int
        Values in mask where arr should be masked.

    Returns
    -------
    numpy.ma.MaskedArray
        Masked array where mask equals mask_val.
    """
    arr_masked = np.ma.masked_where(mask == mask_val, arr)
    return arr_masked


def nearly_identical(geoms, p, threshold=0.75):
    """Identify nearly identical geometries

    Parameters
    ----------
    geoms: geopandas.GeoSeries
    p: shapely.Geometry

    Returns
    -------
    pandas.Series
        True/False
    """

    nearly = (geoms.intersection(p).area / p.area) > threshold
    # return index values where nearly is True
    return pd.Series(nearly.index[nearly])
