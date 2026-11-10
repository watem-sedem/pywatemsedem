# implicit testing of the modelinput class
from pathlib import Path

import numpy as np
import pytest

from pywatemsedem.geo.utils import write_arr_as_rst
from pywatemsedem.io.modelinput import Modelinput

# testing normal functioning


def test_modelinput_all():
    """tests for Modelinput class"""
    # Initialization
    file_path = Path("tests") / "io" / "data" / "modelinput"
    ini = file_path / "inifile.ini"
    example = Modelinput(ini, epsg=31370)

    # C-factor
    example.cfactor
    example.cfactor.plot()
    # example.cfactor.hv_plot()

    # Buffers: no data for langegracht
    example.buffers
    example.buffers.plot()
    # example.buffers.hv_plot()

    # DTM
    example.dtm
    example.dtm.plot()
    # example.dtm.hv_plot()

    # K-factor
    example.kfactor
    example.kfactor.plot()
    # example.kfactor.hv_plot()

    # kTC
    example.ktc
    example.ktc.plot()
    # example.ktc.hv_plot()

    # Outlet
    example.outlet
    example.outlet.plot()
    # example.outlet.hv_plot()

    # P-factor
    example.pfactor
    example.pfactor.plot()
    # example.pfactor.hv_plot()

    # landuseparcels
    example.compositelanduse
    # example.landuseparcels.plot()
    # example.landuseparcels.hv_plot()

    # PTEF
    example.ptef
    example.ptef.plot()
    # example.ptef.hv_plot()

    # riversegments
    example.riversegments
    example.riversegments.plot()
    # example.riversegments.hv_plot()

    # riverrouting
    example.riverrouting
    example.riverrouting.plot()
    # example.riverrouting.hv_plot()

    ## sewers
    # example.sewers
    # example.sewers.plot()
    ## example.sewers.hv_plot()

    # upstream segments
    example.upstream_segments

    # adjecant segments
    example.adjacent_segments


def _modelinput():
    """Return a Modelinput instance on the test data."""
    ini = Path("tests") / "io" / "data" / "modelinput" / "inifile.ini"
    return Modelinput(ini, epsg=31370)


def test_sewers_id():
    """Test the sewers id raster holds the endpoint type of the sewer pixels."""
    example = _modelinput()

    sewers_id = example.sewers_id
    assert sewers_id is example.sewers_id
    assert sewers_id.file_path == example.modelinputfolder / "sewers_id.rst"
    type_ids, counts = np.unique(sewers_id.arr, return_counts=True)
    assert dict(zip(type_ids.tolist(), counts.tolist())) == {0: 48970, 1: 394, 2: 80}

    # the plot title is only drawn when given
    _, ax = sewers_id.plot()
    assert ax.get_title() == ""
    _, ax = sewers_id.plot(title="Endpoint types")
    assert ax.get_title() == "Endpoint types"


def test_sewers_id_missing(tmp_path):
    """Test sewers_id is None if the model input has no sewers id raster."""
    example = _modelinput()
    example.modelinputfolder = tmp_path

    assert example.sewers_id is None


@pytest.mark.parametrize("value", [-1, 1.5])
def test_sewers_id_invalid(tmp_path, value):
    """Test a sewers id raster with negative or non-integer values is refused."""
    example = _modelinput()
    arr = np.zeros(example.mask.arr.shape, dtype=np.float32)
    arr[10, 10] = value
    profile = example.rp.rasterio_profile
    profile["driver"] = "GTiff"
    raster = tmp_path / "sewers_id.tif"
    write_arr_as_rst(arr, raster, "float32", profile)

    with pytest.raises(ValueError, match="non-negative integer type ids"):
        example.sewers_id = raster
