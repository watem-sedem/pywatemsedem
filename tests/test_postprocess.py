"""Test functions for postprocessing functions"""

import shutil
import warnings
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
from conftest import folder_core, ini_file, scenario_data

from pywatemsedem.geo.utils import load_raster
from pywatemsedem.io.modelinput import Modelinput
from pywatemsedem.postprocess import PostProcess


def _synthetic_postprocess():
    """Create a PostProcess object on a synthetic 1x4 grid.

    Pixel 1 routes to pixel 2, pixel 2 routes to pixel 3 (60%) and pixel 4
    (40%) and pixel 3 routes to river pixel 4. In pixel 2, 5 kg enters the
    sewer, in pixel 4, all incoming sediment is exported to the river. The
    erosion and deposition per pixel are set independently of the routing.
    """
    pp = object.__new__(PostProcess)
    pp._rp = SimpleNamespace(resolution=20, nodata=-9999.0)
    pp.modelinput = SimpleNamespace()
    pp.modeloutput = SimpleNamespace(
        routing=pd.DataFrame(
            {
                "col": [1, 2, 3],
                "row": [1, 1, 1],
                "target1col": [2, 3, 4],
                "target1row": [1, 1, 1],
                "part1": [1.0, 0.6, 1.0],
                "target2col": [-99, 4, -99],
                "target2row": [-99, 1, -99],
                "part2": [0.0, 0.4, 0.0],
            }
        ),
        sedi_out=SimpleNamespace(arr=np.array([[10.0, 25.0, 12.0, 0.0]])),
        sewer_in=SimpleNamespace(arr=np.array([[0.0, 5.0, 0.0, 0.0]])),
        sedi_export=SimpleNamespace(arr=np.array([[0.0, 0.0, 0.0, 22.0]])),
    )
    pp._erosion = SimpleNamespace(arr=np.array([[10.0, 20.0, 0.0, -9999.0]]))
    pp._deposition = SimpleNamespace(arr=np.array([[0.0, 5.0, 3.0, -9999.0]]))
    return pp


def test_calculate_sediment_balance_synthetic():
    """Test the sediment balance on a synthetic 1x4 grid.

    Pixels 1 and 2 form element 1, pixels 3 and 4 form element 2.
    """
    pp = _synthetic_postprocess()
    elements = SimpleNamespace(arr=np.array([[1, 1, 2, 2]]))

    df = pp.calculate_sediment_balance(elements)

    assert df.columns.tolist() == [
        "id",
        "npixels",
        "area",
        "sedi_in",
        "sedi_out",
        "sewer_in",
        "sedi_exp",
        "deposition",
        "erosion",
        "gross_depo",
        "gross_eros",
        "eSTE",
    ]
    assert df["id"].tolist() == [1, 2]
    assert df["npixels"].tolist() == [2, 2]
    np.testing.assert_allclose(df["area"], [800.0, 800.0])
    # element 1: no inflow, 25 kg leaves via pixel 2 (the arrow from pixel 1 to
    # pixel 2 stays within the element) and 5 kg enters the sewer
    # element 2: 25 kg flows in from pixel 2 (15 kg to pixel 3 and 10 kg to
    # pixel 4), the arrow from pixel 3 to 4 stays within the element, so no
    # sediment leaves via routing, and 22 kg is exported to the river
    np.testing.assert_allclose(df["sedi_in"], [0.0, 25.0])
    np.testing.assert_allclose(df["sedi_out"], [25.0, 0.0])
    np.testing.assert_allclose(df["sewer_in"], [5.0, 0.0])
    np.testing.assert_allclose(df["sedi_exp"], [0.0, 22.0])
    np.testing.assert_allclose(df["deposition"], [0.0, 3.0])
    np.testing.assert_allclose(df["erosion"], [30.0, 0.0])
    # gross erosion and deposition are summed separately, nodata is not counted
    np.testing.assert_allclose(df["gross_depo"], [5.0, 3.0])
    np.testing.assert_allclose(df["gross_eros"], [30.0, 0.0])
    # no inflow in element 1, so no trapping efficiency
    np.testing.assert_allclose(df["eSTE"], [np.nan, 100.0])
    # for a raster, the sediment balance is stored on the raster object
    pd.testing.assert_frame_equal(elements.df_sediment_balance, df)


def test_calculate_sediment_balance_priority():
    """Test sorting the sediment balance on a sediment balance variable."""
    pp = _synthetic_postprocess()
    elements = SimpleNamespace(arr=np.array([[1, 1, 2, 2]]))

    df = pp.calculate_sediment_balance(elements)
    assert "cum_sum" not in df.columns
    assert "cdf" not in df.columns

    df = pp.calculate_sediment_balance(elements, compute_priority="erosion")
    assert df["id"].tolist() == [1, 2]
    # only positive values contribute to the cumulative distribution
    np.testing.assert_allclose(df["cum_sum"], [30.0, np.nan])
    np.testing.assert_allclose(df["cdf"], [100.0, np.nan])

    df = pp.calculate_sediment_balance(elements, compute_priority="sedi_in")
    assert df["id"].tolist() == [2, 1]
    np.testing.assert_allclose(df["cum_sum"], [25.0, np.nan])
    np.testing.assert_allclose(df["cdf"], [100.0, np.nan])

    with pytest.raises(ValueError, match="compute_priority"):
        pp.calculate_sediment_balance(elements, compute_priority="unknown")


def test_calculate_sediment_balance_positive_ids():
    """Test that only positive ids are considered as elements."""
    pp = _synthetic_postprocess()
    elements = SimpleNamespace(arr=np.array([[0, -1, 2, 2]]))

    df = pp.calculate_sediment_balance(elements)
    assert df["id"].tolist() == [2]
    # the sediment from pixel 2 (id -1) flows into element 2
    np.testing.assert_allclose(df["sedi_in"], [25.0])

    elements = SimpleNamespace(arr=np.array([[0, -1, -9999, 0]]))
    with pytest.raises(ValueError, match="No elements"):
        pp.calculate_sediment_balance(elements)


def test_calculate_sediment_balance_grass_strips_landuse():
    """Test that only grass strip pixels (landuse -6) belong to a grass strip.

    Pixel 2 is infrastructure (-2) in the model, so it does not belong to
    grass strip 1.
    """
    pp = _synthetic_postprocess()
    compositelanduse = SimpleNamespace(arr=np.array([[-6, -2, -6, -6]]))
    pp.modelinput = SimpleNamespace(compositelanduse=compositelanduse)
    grass_strips = SimpleNamespace(arr=np.array([[1, 1, 2, 2]]))

    # other elements are not restricted to a landuse
    df = pp.calculate_sediment_balance(grass_strips)
    assert df["npixels"].tolist() == [2, 2]

    pp._vct_grass_strips = grass_strips
    df = pp.calculate_sediment_balance(grass_strips)

    assert df["id"].tolist() == [1, 2]
    assert df["npixels"].tolist() == [1, 2]
    # grass strip 1: the 10 kg from pixel 1 to pixel 2 now leaves the strip,
    # the 5 kg sewer inflow in pixel 2 is no longer part of the strip
    # grass strip 2: still receives the 25 kg from pixel 2
    np.testing.assert_allclose(df["sedi_in"], [0.0, 25.0])
    np.testing.assert_allclose(df["sedi_out"], [10.0, 0.0])
    np.testing.assert_allclose(df["sewer_in"], [0.0, 0.0])
    np.testing.assert_allclose(df["sedi_exp"], [0.0, 22.0])


def test_calculate_sediment_balance_parcels_landuse():
    """Test that river, infrastructure, water and grass strip pixels (landuse
    -1, -2, -5, -6) do not belong to a parcel.

    Pixel 2 is infrastructure (-2) and pixel 4 is river (-1) in the model.
    """
    pp = _synthetic_postprocess()
    compositelanduse = SimpleNamespace(arr=np.array([[5, -2, -3, -1]]))
    pp.modelinput = SimpleNamespace(compositelanduse=compositelanduse)
    parcels = SimpleNamespace(arr=np.array([[1, 1, 2, 2]]))

    pp._vct_parcels = parcels
    df = pp.calculate_sediment_balance(parcels)

    assert df["id"].tolist() == [1, 2]
    assert df["npixels"].tolist() == [1, 1]
    # parcel 1: the 10 kg from pixel 1 to pixel 2 leaves the parcel
    # parcel 2: receives 15 kg from pixel 2 and routes 12 kg to the river
    np.testing.assert_allclose(df["sedi_in"], [0.0, 15.0])
    np.testing.assert_allclose(df["sedi_out"], [10.0, 12.0])
    np.testing.assert_allclose(df["sewer_in"], [0.0, 0.0])
    np.testing.assert_allclose(df["sedi_exp"], [0.0, 0.0])
    np.testing.assert_allclose(df["gross_eros"], [10.0, 0.0])


def test_calculate_sediment_balance_regions():
    """Test limiting the sediment balance to regions of interest.

    Element 1 (pixels 1-2) has one pixel in region 1 and one in region 2,
    element 2 (pixel 3) has its pixel in region 2, element 3 (pixel 4) is not
    in a region.
    """
    pp = _synthetic_postprocess()
    elements = SimpleNamespace(arr=np.array([[1, 1, 2, 3]]))
    df_all = pp.calculate_sediment_balance(elements)

    regions = SimpleNamespace(arr=np.array([[1, 2, 2, 0]]))
    df = pp.calculate_sediment_balance(
        elements, compute_priority="sedi_out", regions=regions
    )

    # element 3 is dropped, element 1 is assigned to the lowest region id
    assert df.columns[:2].tolist() == ["id", "region_id"]
    assert df["id"].tolist() == [1, 2]
    assert df["region_id"].tolist() == [1, 2]
    # the sediment balance is computed on all pixels of the element
    pd.testing.assert_frame_equal(
        df.drop(columns=["region_id", "cum_sum", "cdf"]),
        df_all[df_all["id"] != 3].reset_index(drop=True),
    )
    # the cumulative distribution only holds the elements in the regions
    np.testing.assert_allclose(df["cdf"].iloc[-1], 100.0)

    # region with most pixels of the element
    elements = SimpleNamespace(arr=np.array([[1, 1, 1, 2]]))
    regions = SimpleNamespace(arr=np.array([[1, 2, 2, 0]]))
    df = pp.calculate_sediment_balance(elements, regions=regions)
    assert df["id"].tolist() == [1]
    assert df["region_id"].tolist() == [2]

    with pytest.raises(ValueError, match=r"No regions \(positive ids\) found"):
        pp.calculate_sediment_balance(
            elements, regions=SimpleNamespace(arr=np.array([[0, 0, 0, 0]]))
        )
    with pytest.raises(ValueError, match="No elements found in the regions"):
        pp.calculate_sediment_balance(
            SimpleNamespace(arr=np.array([[1, 1, 0, 0]])),
            regions=SimpleNamespace(arr=np.array([[0, 0, 1, 1]])),
        )


def test_calculate_sediment_balance_parcel_id_recycling():
    """Test the warning if the maximum parcel id (int16) is reached in the
    composite landuse raster."""
    pp = _synthetic_postprocess()
    compositelanduse = SimpleNamespace(arr=np.array([[1, 1, 2, 32767]]))
    pp.modelinput = SimpleNamespace(_compositelanduse=compositelanduse)

    with pytest.warns(UserWarning, match="probably not trustworthy"):
        pp.calculate_sediment_balance(compositelanduse)

    # the check is only done for the composite landuse raster
    other = SimpleNamespace(arr=np.array([[1, 1, 2, 32767]]))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        pp.calculate_sediment_balance(other)


def test_calculate_sediment_balance_invalid_input():
    """Test that the elements must be a raster or vector factory object."""
    pp = _synthetic_postprocess()
    with pytest.raises(TypeError, match="must be a raster"):
        pp.calculate_sediment_balance(np.array([[1, 1, 2, 2]]))


def _copy_shapefile(file_path, folder):
    """Copy a shapefile (with its sidecar files) to a folder, so it can be
    overwritten by the sediment balance."""
    file_path = Path(file_path)
    for f in file_path.parent.glob(f"{file_path.stem}.*"):
        shutil.copy(f, folder / f.name)
    return folder / file_path.name


def _assert_sediment_balance_closes(df):
    """Assert that netto deposition = inflow - outflow - sewer - export."""
    np.testing.assert_allclose(
        df["deposition"] - df["erosion"],
        df["sedi_in"] - df["sedi_out"] - df["sewer_in"] - df["sedi_exp"],
    )
    assert ((df["deposition"] == 0) | (df["erosion"] == 0)).all()


SUBCATCHMENT_BALANCE_COLUMNS = [
    "area",
    "npixels",
    "sedi_in",
    "sedi_out",
    "sdout_ha",
    "sedi_exp",
    "sewer_in",
    "erosion",
    "deposition",
    "gross_eros",
    "gross_depo",
]


def _assert_subcatchment_sediment_balance(
    postprocess_obj, gdf_subcatchments, positive_sedi_out=True
):
    """Assert the sediment balance columns of every subcatchment.

    Every subcatchment polygon is rasterized on the model grid (pixel centres,
    exact as the polygons follow the pixel borders) and its sediment balance is
    computed with ``calculate_sediment_balance``, independent of the other
    (possibly nested) subcatchments. If ``positive_sedi_out``, sediment must
    leave every subcatchment (not the case for the subcatchment of a pit).
    """
    from rasterio.features import rasterize

    assert set(SUBCATCHMENT_BALANCE_COLUMNS) <= set(gdf_subcatchments.columns)
    shape = postprocess_obj.modelinput.mask.arr.shape
    transform = postprocess_obj.rp.rasterio_profile["transform"]
    for _, row in gdf_subcatchments.iterrows():
        mask = rasterize([(row.geometry, 1)], out_shape=shape, transform=transform)
        elements = SimpleNamespace(arr=np.where(mask == 1, row["id"], 0))
        expected = postprocess_obj.calculate_sediment_balance(elements).iloc[0]
        for column in SUBCATCHMENT_BALANCE_COLUMNS:
            if column == "sdout_ha":
                continue
            np.testing.assert_allclose(row[column], expected[column], rtol=1e-6)
        np.testing.assert_allclose(
            row["sdout_ha"], row["sedi_out"] / 1000 / (row["area"] / 10000)
        )
    if positive_sedi_out:
        assert (gdf_subcatchments["sedi_out"] > 0).all()
    assert "AREA_HA" not in gdf_subcatchments.columns
    assert "eSTE" not in gdf_subcatchments.columns


def test_calculate_sediment_balance_raster(postprocess_obj):
    """Test the sediment balance on a raster factory object (parcels)."""
    compositelanduse = postprocess_obj.modelinput.compositelanduse
    df = postprocess_obj.calculate_sediment_balance(compositelanduse)

    assert df is compositelanduse.df_sediment_balance
    arr = compositelanduse.arr
    assert df["id"].tolist() == np.unique(arr[arr > 0]).tolist()

    # area (m²) equals the number of parcel pixels times the pixel area
    resolution = postprocess_obj.rp.resolution
    n_pixels = pd.Series(arr[arr > 0]).value_counts()
    np.testing.assert_allclose(
        df.set_index("id")["area"].sort_index(),
        n_pixels.sort_index() * resolution**2,
    )
    _assert_sediment_balance_closes(df)

    # the gross erosion and deposition of all parcels equal those of the
    # erosion and deposition rasters (created by the sediment balance) in the
    # parcels
    nodata = postprocess_obj.rp.nodata
    for column, raster in [
        ("gross_eros", postprocess_obj.erosion),
        ("gross_depo", postprocess_obj.deposition),
    ]:
        cond = (arr > 0) & (raster.arr != nodata)
        np.testing.assert_allclose(df[column].sum(), raster.arr[cond].sum(), rtol=1e-6)


def test_postprocess_init(postprocess_obj):
    """Test PostProcess initialization with a function-scoped fixture."""

    assert postprocess_obj.ini == ini_file
    assert postprocess_obj.postprocessing_folder.name == "postprocess"
    assert postprocess_obj.epsg == 31370
    assert postprocess_obj.postprocessing_folder.exists()


def test_routing_non_river_property(postprocess_obj):
    """Test routing_non_river removes river-source rows from real test data."""

    routing = postprocess_obj.modeloutput.routing
    rows, cols = np.where(postprocess_obj.modelinput.compositelanduse.arr == -1)
    river_coords = set(zip(rows + 1, cols + 1))
    routing_coords = set(zip(routing["row"], routing["col"]))
    expected_removed = routing_coords.intersection(river_coords)

    routing_non_river = postprocess_obj.routing_non_river
    filtered_coords = set(zip(routing_non_river["row"], routing_non_river["col"]))

    assert expected_removed
    assert filtered_coords.isdisjoint(river_coords)
    assert len(routing_non_river) < len(routing)
    assert routing_non_river is postprocess_obj.routing_non_river
    assert routing_non_river.file_path.exists()


def test_routing_river_property(postprocess_obj):
    """Test routing_river keeps only river-source rows from real test data."""

    routing = postprocess_obj.modeloutput.routing
    rows, cols = np.where(postprocess_obj.modelinput.compositelanduse.arr == -1)
    river_coords = set(zip(rows + 1, cols + 1))
    routing_coords = set(zip(routing["row"], routing["col"]))
    expected_kept = routing_coords.intersection(river_coords)

    routing_river = postprocess_obj.routing_river
    kept_coords = set(zip(routing_river["row"], routing_river["col"]))

    assert expected_kept
    assert kept_coords.issubset(river_coords)
    assert kept_coords == expected_kept
    assert len(routing_river) + len(postprocess_obj.routing_non_river) == len(routing)
    assert routing_river is postprocess_obj.routing_river
    assert routing_river.file_path.exists()


def test_routing_pits_property(postprocess_obj):
    """Test routing_pits holds the pixels without outgoing routing."""

    assert postprocess_obj._routing_pits is None

    pits = postprocess_obj.routing_pits
    assert pits is postprocess_obj.routing_pits
    assert pits.file_path == postprocess_obj.postprocessing_folder / "routing_pits.rst"
    assert pits.file_path.exists()

    nodata = postprocess_obj.rp.nodata
    in_domain = postprocess_obj.modelinput.mask.arr != nodata
    arr = pits.arr

    # nodata outside the model domain, zero or a pit id inside
    np.testing.assert_array_equal(arr[~in_domain], nodata)
    assert np.all(arr[in_domain] >= 0)

    # pits are numbered 1..n
    ids = np.sort(arr[arr > 0])
    np.testing.assert_array_equal(ids, np.arange(1, ids.size + 1))
    assert ids.size == 8

    # a pit is no routing source, no river, no sewer and no outlet
    routing = postprocess_obj.modeloutput.routing
    is_pit = arr > 0
    rows, cols = np.nonzero(is_pit)
    pit_coords = set(zip(rows + 1, cols + 1))
    assert pit_coords.isdisjoint(zip(routing["row"], routing["col"]))
    assert not np.any(postprocess_obj.modelinput.compositelanduse.arr[is_pit] == -1)
    assert not np.any(postprocess_obj.modeloutput.sewer_in.arr[is_pit] > 0)
    assert not np.any(postprocess_obj.modelinput.outlet.arr[is_pit] == 1)

    # pit ids are ordered from the highest to the lowest incoming sediment
    arr_sedi_in = postprocess_obj.modeloutput.sedi_in.arr
    sedi_in_by_id = [arr_sedi_in[arr == i][0] for i in range(1, ids.size + 1)]
    assert sedi_in_by_id == sorted(sedi_in_by_id, reverse=True)

    # the raster can be used as elements in the sediment balance
    df = postprocess_obj.calculate_sediment_balance(pits).sort_values("id")
    assert df["id"].tolist() == ids.tolist()
    np.testing.assert_allclose(df["sedi_in"], sedi_in_by_id, rtol=1e-4)
    np.testing.assert_allclose(df["sedi_out"], 0)


def test_routing_pits_none(postprocess_obj):
    """Test routing_pits is None when every pixel is a routing source."""

    nodata = postprocess_obj.rp.nodata
    rows, cols = np.nonzero(postprocess_obj.modelinput.mask.arr != nodata)
    postprocess_obj.modeloutput._routing = pd.DataFrame(
        {"row": rows + 1, "col": cols + 1}
    )

    assert postprocess_obj.make_routing_pits() is None
    assert postprocess_obj.routing_pits is None
    assert not (postprocess_obj.postprocessing_folder / "routing_pits.rst").exists()
    assert postprocess_obj.vct_routing_pits is None


def test_vct_routing_pits_property(postprocess_obj):
    """Test vct_routing_pits holds a point per pit of routing_pits."""

    pits = postprocess_obj.vct_routing_pits
    assert pits is postprocess_obj.vct_routing_pits
    assert pits.file_path == postprocess_obj.postprocessing_folder / "routing_pits.shp"
    assert pits.file_path.exists()

    gdf = pits.geodata
    arr = postprocess_obj.routing_pits.arr
    assert gdf["id"].tolist() == list(range(1, int(arr.max()) + 1))
    # every point lies on the pixel of its pit
    np.testing.assert_array_equal(arr[gdf["row"] - 1, gdf["col"] - 1], gdf["id"])
    arr_sedi_in = postprocess_obj.modeloutput.sedi_in.arr
    np.testing.assert_allclose(
        gdf["sedi_in"], arr_sedi_in[gdf["row"] - 1, gdf["col"] - 1], rtol=1e-6
    )
    assert gdf["sedi_in"].is_monotonic_decreasing

    # the subcatchment of every pit can be delineated
    postprocess_obj.identify_subcatchments("vct_routing_pits")
    subcatchments = pits.vct_subcatchments.geodata
    assert sorted(subcatchments["id"].astype(int).tolist()) == gdf["id"].tolist()
    _assert_subcatchment_sediment_balance(
        postprocess_obj, subcatchments, positive_sedi_out=False
    )

    # the plot title is only drawn when given
    assert pits.plot().get_title() == ""
    assert pits.vct_subcatchments.plot().get_title() == ""
    title = "Routing pit subcatchments"
    assert pits.vct_subcatchments.plot(title=title).get_title() == title


def test_vct_routing_property(postprocess_obj):
    """Test vct_routing property access and resulting vector object."""

    routing = postprocess_obj.vct_routing

    assert routing is postprocess_obj.vct_routing
    assert routing.file_path.exists()
    assert routing.file_path.suffix == ".shp"
    assert not routing.geodata.empty
    assert "sedi_out" in routing.geodata.columns
    ax = routing.plot(
        show_mask=True,
        show_river=True,
        show_labels=False,
    )
    assert ax is not None


def test_vct_routing_missing_property(postprocess_obj):
    """Test vct_routing_missing property; None when routing_missing is empty."""

    if postprocess_obj.modeloutput.routing_missing.empty:
        assert postprocess_obj.vct_routing_missing is None
        return

    missing = postprocess_obj.vct_routing_missing

    assert missing is postprocess_obj.vct_routing_missing
    assert missing.file_path.exists()
    assert missing.file_path.suffix == ".shp"
    assert not missing.geodata.empty
    assert "sedi_out" in missing.geodata.columns


def test_vct_routing_non_river_property(postprocess_obj):
    """Test vct_routing_non_river property; sources are land pixels only."""

    non_river = postprocess_obj.vct_routing_non_river

    assert non_river is postprocess_obj.vct_routing_non_river
    assert non_river.file_path.exists()
    assert non_river.file_path.suffix == ".shp"
    assert not non_river.geodata.empty
    assert "sedi_out" in non_river.geodata.columns
    # every source pixel must be a land pixel (lnduSource != -1)
    assert (non_river.geodata["lnduSource"] != -1).all()


def test_vct_routing_river_property(postprocess_obj):
    """Test vct_routing_river property; sources are river pixels only."""

    river = postprocess_obj.vct_routing_river

    assert river is postprocess_obj.vct_routing_river
    assert river.file_path.exists()
    assert river.file_path.suffix == ".shp"
    assert not river.geodata.empty
    assert "sedi_out" in river.geodata.columns
    # every source pixel must be a river pixel (lnduSource == -1)
    assert (river.geodata["lnduSource"] == -1).all()


def _assert_sink_vector_properties(vector_obj, raster_path, expected_type):
    """Assert sink vector values and metadata against source raster."""

    assert vector_obj.file_path.exists()
    assert vector_obj.file_path.suffix == ".shp"
    assert not vector_obj.geodata.empty

    gdf = vector_obj.geodata.sort_values("sediment", ascending=False).reset_index(
        drop=True
    )
    arr_sink, profile = load_raster(raster_path)

    nodata = profile["nodata"]
    if pd.isna(nodata):
        arr_valid = arr_sink[~np.isnan(arr_sink) & (arr_sink != 0)]
    else:
        arr_valid = arr_sink[
            (~np.isnan(arr_sink)) & (arr_sink != nodata) & (arr_sink != 0)
        ]

    expected_sediment_pool = np.round(arr_valid / 1000, 3)
    expected_sediment_pool = expected_sediment_pool[expected_sediment_pool >= 0.001]

    actual_sediment = gdf["sediment"].to_numpy()
    for value in actual_sediment:
        assert np.any(np.isclose(expected_sediment_pool, value, atol=1e-3))

    assert (actual_sediment >= 0.001).all()
    assert len(actual_sediment) <= len(expected_sediment_pool)
    assert (gdf["type"] == expected_type).all()
    np.testing.assert_allclose(gdf["cumsum"].to_numpy(), np.cumsum(actual_sediment))
    np.testing.assert_allclose(gdf["cumperc"].iloc[-1], 100.0)


def test_vct_sedi_export_property(postprocess_obj):
    """Test vct_sedi_export property access and resulting vector object."""

    sedi_export = postprocess_obj.vct_sedi_export

    assert sedi_export is postprocess_obj.vct_sedi_export
    _assert_sink_vector_properties(
        sedi_export,
        postprocess_obj.modeloutput.sedi_export.file_path,
        "river",
    )


def test_vct_sewer_in_property(postprocess_obj):
    """Test vct_sewer_in property access and resulting vector values."""

    sewer_in = postprocess_obj.vct_sewer_in

    assert sewer_in is postprocess_obj.vct_sewer_in
    _assert_sink_vector_properties(
        sewer_in,
        postprocess_obj.modeloutput.sewer_in.file_path,
        "sewer",
    )

    # every point holds the endpoint type of its pixel (sewers_id raster)
    gdf = sewer_in.geodata
    x_left, _, _, y_upper = postprocess_obj.rp.bounds
    resolution = postprocess_obj.rp.resolution
    rows = ((y_upper - gdf.geometry.y) // resolution).astype(int)
    cols = ((gdf.geometry.x - x_left) // resolution).astype(int)
    arr_sewers_id = postprocess_obj.modelinput.sewers_id.arr
    np.testing.assert_array_equal(gdf["type_id"], arr_sewers_id[rows, cols])
    assert set(gdf["type_id"]) == {1, 2}

    # the sediment per endpoint type is the sewer_in on the pixels of that type
    arr_sewer_in = postprocess_obj.modeloutput.sewer_in.arr
    sediment = gdf.groupby("type_id")["sediment"].sum()
    for type_id in (1, 2):
        expected = arr_sewer_in[arr_sewers_id == type_id].sum() / 1000
        np.testing.assert_allclose(sediment[type_id], expected, atol=0.01)


def test_vct_sewer_in_without_sewers_id(postprocess_obj, monkeypatch):
    """Test vct_sewer_in has no type_id if the model input has no sewers id."""

    monkeypatch.setattr(Modelinput, "sewers_id", property(lambda self: None))

    gdf = postprocess_obj.vct_sewer_in.geodata

    assert not gdf.empty
    assert "type_id" not in gdf.columns


def test_vct_sinks_property(postprocess_obj):
    """Test vct_sinks property access and merged sink consistency."""

    sinks = postprocess_obj.vct_sinks

    assert sinks is postprocess_obj.vct_sinks
    assert sinks.file_path.exists()
    assert sinks.file_path.suffix == ".shp"
    assert not sinks.geodata.empty

    gdf = sinks.geodata.sort_values("sediment", ascending=False).reset_index(drop=True)
    expected = pd.concat(
        [
            postprocess_obj.vct_sedi_export.geodata,
            postprocess_obj.vct_sewer_in.geodata,
        ],
        ignore_index=True,
    )
    expected = expected.sort_values("sediment", ascending=False).reset_index(drop=True)

    np.testing.assert_allclose(
        np.sort(gdf["sediment"].to_numpy()),
        np.sort(expected["sediment"].to_numpy()),
        atol=1e-3,
    )
    assert (gdf["sediment"] >= 0.001).all()
    assert set(gdf["type"].unique()) == {"river", "sewer"}
    # only sewer sinks have an endpoint type
    assert gdf.loc[gdf["type"] == "sewer", "type_id"].notna().all()
    assert gdf.loc[gdf["type"] == "river", "type_id"].isna().all()
    assert gdf["sediment"].is_monotonic_decreasing
    np.testing.assert_allclose(
        gdf["cumsum"].to_numpy(), np.cumsum(gdf["sediment"].to_numpy())
    )
    np.testing.assert_allclose(gdf["cumperc"].iloc[-1], 100.0)


def test_convert_output_rsts_to_ton(postprocess_obj):
    """Test convert_output_rsts_to_ton writes ton rasters and exposes them on self."""

    result = postprocess_obj.convert_output_rsts_to_ton()

    assert result is None

    expected_attrs = {
        "sedi_out_ton": postprocess_obj.modeloutput.sedi_out,
        "sedi_in_ton": postprocess_obj.modeloutput.sedi_in,
        "watereros_ton": postprocess_obj.modeloutput.watereros_kg,
        "sedi_export_ton": postprocess_obj.modeloutput.sedi_export,
    }

    for attr_name, src in expected_attrs.items():
        assert hasattr(postprocess_obj, attr_name)
        ton_raster = getattr(postprocess_obj, attr_name)

        assert ton_raster.file_path.exists()
        assert ton_raster.file_path.parent == postprocess_obj.postprocessing_folder

        src_stem = src.file_path.stem
        if "_kg" in src_stem:
            assert ton_raster.file_path.name == src.file_path.name.replace(
                "_kg", "_ton"
            )
        else:
            assert ton_raster.file_path.stem == f"{src_stem}_ton"

        nodata = postprocess_obj.rp.nodata
        arr_src = src.arr
        arr_ton = ton_raster.arr
        valid = arr_src != nodata
        np.testing.assert_allclose(arr_ton[valid], arr_src[valid] / 1000.0, atol=1e-6)


def test_split_watereros(postprocess_obj):
    """Test split_watereros splits watereros in erosion/deposition."""

    result = postprocess_obj.split_watereros()

    assert result is None

    erosion = postprocess_obj.erosion
    deposition = postprocess_obj.deposition
    assert erosion.file_path == postprocess_obj.postprocessing_folder / "Erosion_kg.rst"
    assert deposition.file_path == (
        postprocess_obj.postprocessing_folder / "Deposition_kg.rst"
    )
    assert erosion.file_path.exists()
    assert deposition.file_path.exists()

    nodata = postprocess_obj.rp.nodata
    arr_watereros = postprocess_obj.modeloutput.watereros_kg.arr
    valid = arr_watereros != nodata

    # nodata is retained
    np.testing.assert_array_equal(erosion.arr[~valid], nodata)
    np.testing.assert_array_equal(deposition.arr[~valid], nodata)

    # both rasters are positive and split watereros
    assert np.all(erosion.arr[valid] >= 0)
    assert np.all(deposition.arr[valid] >= 0)
    assert np.any(erosion.arr[valid] > 0)
    assert np.any(deposition.arr[valid] > 0)
    np.testing.assert_allclose(
        deposition.arr[valid] - erosion.arr[valid], arr_watereros[valid], rtol=1e-6
    )
    np.testing.assert_allclose(
        erosion.arr[valid], np.where(arr_watereros < 0, -arr_watereros, 0)[valid]
    )


def test_erosion_deposition_property(postprocess_obj):
    """Test erosion and deposition properties are created on first access."""

    assert postprocess_obj._erosion is None
    assert postprocess_obj._deposition is None

    # accessing one of both creates both rasters
    deposition = postprocess_obj.deposition
    assert postprocess_obj._erosion is not None
    assert deposition.file_path == (
        postprocess_obj.postprocessing_folder / "Deposition_kg.rst"
    )
    assert postprocess_obj.deposition is deposition


def test_sedi_out_cumulative_property(postprocess_obj):
    """Test sedi_out_cumulative property merges sedi_out and cumulative."""

    assert postprocess_obj._sedi_out_cumulative is None

    sedi_out_cumulative = postprocess_obj.sedi_out_cumulative
    assert sedi_out_cumulative.file_path == (
        postprocess_obj.postprocessing_folder / "SediOut_cumulative_kg.rst"
    )
    assert sedi_out_cumulative.file_path.exists()

    nodata = postprocess_obj.rp.nodata
    arr_out = sedi_out_cumulative.arr
    arr_sedi_out = postprocess_obj.modeloutput.sedi_out.arr
    arr_cumulative = postprocess_obj.modeloutput.cumulative.arr
    river = postprocess_obj.modelinput.riversegments.arr > 0
    valid = arr_sedi_out != nodata

    # nodata is retained
    np.testing.assert_array_equal(arr_out[~valid], nodata)

    # land pixels hold sedi_out, river pixels hold cumulative
    np.testing.assert_allclose(arr_out[valid & ~river], arr_sedi_out[valid & ~river])
    np.testing.assert_allclose(arr_out[valid & river], arr_cumulative[valid & river])
    assert np.any(arr_out[valid & river] > 0)


def test_merge_sedi_out_cumulative_segments(postprocess_obj):
    """Test merge_sedi_out_cumulative only retains the selected segments."""

    arr_segments = postprocess_obj.modelinput.riversegments.arr
    segment_ids = np.unique(arr_segments[arr_segments > 0])
    retained = segment_ids[:2].tolist()

    result = postprocess_obj.merge_sedi_out_cumulative(segments_to_retain=retained)

    assert result is None

    arr_out = postprocess_obj.sedi_out_cumulative.arr
    arr_sedi_out = postprocess_obj.modeloutput.sedi_out.arr
    arr_cumulative = postprocess_obj.modeloutput.cumulative.arr
    valid = arr_sedi_out != postprocess_obj.rp.nodata
    river = arr_segments > 0
    in_retained = valid & np.isin(arr_segments, retained)
    not_retained = valid & river & ~in_retained

    np.testing.assert_allclose(arr_out[in_retained], arr_cumulative[in_retained])
    np.testing.assert_array_equal(arr_out[not_retained], 0)
    np.testing.assert_allclose(arr_out[valid & ~river], arr_sedi_out[valid & ~river])


def test_calculate_sediment_balance_vector(postprocess_obj):
    """Test the sediment balance on a vector factory object (grass strips)."""
    postprocess_obj.vct_grass_strips = _copy_shapefile(
        scenario_data.grass_strips, postprocess_obj.postprocessing_folder
    )
    vct_grass_strips = postprocess_obj.vct_grass_strips
    n_grass_strips = len(vct_grass_strips.geodata)

    df = postprocess_obj.calculate_sediment_balance(
        vct_grass_strips, compute_priority="eSTE"
    )

    assert df["eSTE"].dropna().is_monotonic_decreasing
    _assert_sediment_balance_closes(df)

    # for a vector, the sediment balance columns are added to the geodata
    gdf = vct_grass_strips.geodata
    assert len(gdf) == n_grass_strips
    assert set(df.columns).issubset(gdf.columns)
    pd.testing.assert_frame_equal(
        gdf.set_index("id").loc[df["id"], df.columns[1:]],
        df.set_index("id"),
        check_dtype=False,
    )

    # the geodata with the sediment balance is written to the vector file
    gdf_file = gpd.read_file(vct_grass_strips.file_path)
    assert len(gdf_file) == n_grass_strips
    assert {"sedi_in", "sedi_out", "deposition", "eSTE", "cdf"}.issubset(
        gdf_file.columns
    )

    # a second run replaces the sediment balance columns
    postprocess_obj.calculate_sediment_balance(vct_grass_strips)
    columns = vct_grass_strips.geodata.columns
    assert len(columns) == len(gdf.columns) - 2
    assert "cum_sum" not in columns
    assert "cdf" not in columns


def test_calculate_sediment_balance_vector_landuse(postprocess_obj):
    """Test that the grass strips only hold the grass strip pixels of the model."""
    postprocess_obj.vct_grass_strips = _copy_shapefile(
        scenario_data.grass_strips, postprocess_obj.postprocessing_folder
    )
    df = postprocess_obj.calculate_sediment_balance(postprocess_obj.vct_grass_strips)

    # every grass strip pixel (landuse -6) of the model belongs to exactly one
    # grass strip, pixels with another landuse do not belong to a grass strip
    arr_landuse = postprocess_obj.modelinput.compositelanduse.arr
    assert df["npixels"].sum() == (arr_landuse == -6).sum()
    _assert_sediment_balance_closes(df)


def test_calculate_sediment_balance_vector_parcels_landuse(postprocess_obj):
    """Test that the parcels hold no river, infrastructure, water or grass strip
    pixels of the model."""
    postprocess_obj.vct_parcels = _copy_shapefile(
        scenario_data.parcels, postprocess_obj.postprocessing_folder
    )
    vct_parcels = postprocess_obj.vct_parcels
    arr_ids, valid = postprocess_obj._element_ids(vct_parcels)

    arr_landuse = postprocess_obj.modelinput.compositelanduse.arr
    assert not np.isin(arr_landuse[valid], [-1, -2, -5, -6]).any()
    # without the landuse restriction, these pixels are touched by a parcel
    arr_ids_all = vct_parcels.rasterize(
        postprocess_obj.modelinput.mask.file_path,
        postprocess_obj.epsg,
        col="id",
        dtype_raster="integer",
        gdal=False,
    )
    assert np.isin(arr_landuse[arr_ids_all > 0], [-1, -2, -5, -6]).any()

    df = postprocess_obj.calculate_sediment_balance(vct_parcels)
    assert df["npixels"].sum() == valid.sum()
    _assert_sediment_balance_closes(df)


@pytest.mark.parametrize(
    "x_coord, y_coord, poi_id, filename, should_raise, expected_ids",
    [
        pytest.param(
            [165570.4, 164464.4],
            [168768, 166967.9],
            [7, 8],
            "poi_test.shp",
            False,
            [7, 8],
            id="multiple_points_with_matching_ids",
        ),
        pytest.param(
            [165570.4],
            [168768],
            [7],
            "poi_single_test.shp",
            False,
            [7],
            id="single_point",
        ),
        pytest.param(
            [165570.4, 164464.4],
            [168768, 166967.9],
            [7],
            "poi_invalid_ids.shp",
            True,
            None,
            id="invalid_id_count",
        ),
    ],
)
def test_add_poi(
    postprocess_obj,
    x_coord,
    y_coord,
    poi_id,
    filename,
    should_raise,
    expected_ids,
):
    """Test add_poi with valid and invalid coordinate/id argument combinations.

    Parameters
    ----------
    postprocess_obj: pywatemsedem.postprocess.PostProcess
        Function-scoped PostProcess fixture configured on test data.
    x_coord: list[float]
        X coordinate values passed to ``add_poi``.
    y_coord: list[float]
        Y coordinate values passed to ``add_poi``.
    poi_id: list[int]
        POI identifiers passed to ``add_poi``.
    filename: str
        Output shapefile name passed to ``add_poi``.
    should_raise: bool
        If ``True``, the call is expected to raise ``ValueError``.
    expected_ids: list[int] | None
        Expected ids in output vector for valid scenarios.
    """

    if should_raise:
        with pytest.raises(ValueError, match="must have the same length"):
            postprocess_obj.add_poi(
                x_coord,
                y_coord,
                id=poi_id,
                filename=filename,
            )
        return

    poi_path = postprocess_obj.add_poi(
        x_coord,
        y_coord,
        id=poi_id,
        filename=filename,
    )

    assert poi_path.exists()
    assert poi_path.parent == postprocess_obj.postprocessing_folder

    poi_vector = postprocess_obj.vct_poi
    assert poi_vector.file_path == poi_path
    assert len(poi_vector.geodata) == len(expected_ids)
    assert sorted(poi_vector.geodata["id"].astype(int).tolist()) == expected_ids


def test_vct_buffers_property(postprocess_obj):
    """Test vct_buffers property access and resulting vector object."""

    buffers = postprocess_obj.vct_buffers

    assert buffers is postprocess_obj.vct_buffers
    assert buffers.file_path.exists()
    assert buffers.file_path.suffix == ".shp"
    assert not buffers.geodata.empty
    assert "id" in buffers.geodata.columns
    assert hasattr(buffers, "vct_subcatchments")
    assert buffers.vct_subcatchments is None


def test_identify_subcatchments_buffers(postprocess_obj):
    """Test identify_subcatchments for buffers and coupled output."""

    out = postprocess_obj.identify_subcatchments("vct_buffers", individually=False)

    assert out.exists()
    assert out.parent == postprocess_obj.postprocessing_folder
    assert out.name == f"{postprocess_obj.vct_buffers.file_path.stem}_subcatchments.shp"
    # The "buffers" working subfolder only ever held intermediate
    # delineation helper files and is removed once the final result has
    # been copied to the main postprocessing folder.
    assert not (postprocess_obj.postprocessing_folder / "buffers").exists()

    subcatchments = postprocess_obj.vct_buffers.vct_subcatchments
    assert subcatchments.file_path == out
    assert not subcatchments.geodata.empty
    assert "id" in subcatchments.geodata.columns
    assert "VALUE" not in subcatchments.geodata.columns
    assert len(subcatchments.geodata) == len(postprocess_obj.vct_buffers.geodata)
    assert sorted(subcatchments.geodata["id"].astype(int).tolist()) == sorted(
        postprocess_obj.vct_buffers.geodata["id"].astype(int).tolist()
    )
    _assert_subcatchment_sediment_balance(postprocess_obj, subcatchments.geodata)


def test_calculate_sediment_balance_buffers_raster(postprocess_obj):
    """Test the sediment balance on the modelinput buffers raster.

    Every buffer consists of its outlet pixel (buffer id) and its body pixels
    (buffer id + 2^14).
    """
    buffers = postprocess_obj.modelinput.buffers
    df = postprocess_obj.calculate_sediment_balance(buffers)

    arr_buffers = buffers.arr
    arr_buffers = arr_buffers[arr_buffers > 0].astype(int)
    arr_buffers = np.where(arr_buffers > 2**14, arr_buffers - 2**14, arr_buffers)
    n_pixels = pd.Series(arr_buffers).value_counts().sort_index()
    assert df["id"].tolist() == n_pixels.index.tolist()
    assert df["npixels"].tolist() == n_pixels.tolist()
    _assert_sediment_balance_closes(df)


def test_calculate_sediment_balance_buffers_vector(postprocess_obj):
    """Test the sediment balance on a buffers shapefile."""
    postprocess_obj.vct_buffers = _copy_shapefile(
        folder_core / "buffers.shp", postprocess_obj.postprocessing_folder
    )
    df = postprocess_obj.calculate_sediment_balance(postprocess_obj.vct_buffers)

    gdf_buffers = postprocess_obj.vct_buffers.geodata
    assert set(df.columns).issubset(gdf_buffers.columns)
    _assert_sediment_balance_closes(df)


def test_identify_subcatchments_multiple_poi(postprocess_obj):
    """Test identify_subcatchments workflow for multiple POIs.

    This test validates argument usage for
    ``identify_subcatchments(target_input, id_column)``:
    - ``target_input="vct_poi"`` to use the POI vector
    - ``id_column="id"`` to map each delineated polygon to input POI ids
    - the output is always named ``<points vector stem>_subcatchments.shp``
    """

    postprocess_obj.add_poi(
        [165570.4, 164464.4],
        [168768, 166967.9],
        id=[11, 12],
        filename="poi_subcatchments_test.shp",
    )

    out = postprocess_obj.identify_subcatchments(
        "vct_poi",
        id_column="id",
    )

    assert out.exists()
    assert out.name == "poi_subcatchments_test_subcatchments.shp"
    assert out.parent == postprocess_obj.postprocessing_folder
    # The "poi" working subfolder only ever held intermediate delineation
    # helper files and is removed once the final result has been copied
    # to the main postprocessing folder.
    assert not (postprocess_obj.postprocessing_folder / "poi").exists()

    subcatchments = postprocess_obj.vct_poi.vct_subcatchments
    assert subcatchments.file_path == out
    assert len(subcatchments.geodata) == 2
    assert sorted(subcatchments.geodata["id"].astype(int).tolist()) == [11, 12]
    assert "target_id" not in subcatchments.geodata.columns
    assert "VALUE" not in subcatchments.geodata.columns
    _assert_subcatchment_sediment_balance(postprocess_obj, subcatchments.geodata)


@pytest.mark.parametrize(
    "source, approach, nmax, threshold",
    [
        pytest.param("sedi_out", "n", 2, None, id="top2_from_sedi_out"),
        pytest.param("sedi_export", "n", 2, None, id="top2_from_sedi_export"),
        pytest.param(
            "sedi_export + sewer_in",
            "percentage",
            None,
            5,
            id="percentage_5",
        ),
        pytest.param(
            "sedi_export + sewer_in",
            "percentage",
            None,
            10,
            id="percentage_10",
        ),
    ],
)
def test_identify_priority_areas(
    postprocess_obj,
    source,
    approach,
    nmax,
    threshold,
):
    """Test identify_priority_areas across supported input scenarios.

    Parameters
    ----------
    postprocess_obj: pywatemsedem.postprocess.PostProcess
        Function-scoped PostProcess fixture configured on test data.
    source: str
        Raster source used to rank priorities. Scenarios cover
        ``sedi_out``, ``sedi_export``, and combined
        ``sedi_export + sewer_in``.
    approach: str
        Selection strategy. ``n`` selects a fixed number, ``percentage`` keeps
        priorities until cumulative contribution exceeds ``threshold``.
    nmax: int | None
        Maximum number of selected priorities for ``approach="n"``.
    threshold: float | None
        Cumulative percentage target for ``approach="percentage"``.
    """

    kwargs = {
        "source": source,
        "approach": approach,
    }
    if nmax is not None:
        kwargs["nmax"] = nmax
    if threshold is not None:
        kwargs["threshold"] = threshold

    out = postprocess_obj.identify_priority_areas(**kwargs)

    assert out is None

    priority_points = postprocess_obj.vct_priority_points
    priority_subcatchments = postprocess_obj.vct_priority_points.vct_subcatchments

    assert priority_points.file_path.exists()
    assert priority_points.file_path.name == "priority_points.shp"
    assert not priority_points.geodata.empty
    assert "id" in priority_points.geodata.columns
    assert "source_val" in priority_points.geodata.columns
    assert "target_id" not in priority_points.geodata.columns
    assert "priority_i" not in priority_points.geodata.columns
    assert "priority_id" not in priority_points.geodata.columns

    assert priority_subcatchments.file_path.exists()
    assert priority_subcatchments.file_path.name == "priority_points_subcatchments.shp"
    assert not priority_subcatchments.geodata.empty
    assert "id" in priority_subcatchments.geodata.columns
    assert "source_val" in priority_subcatchments.geodata.columns
    assert "target_id" not in priority_subcatchments.geodata.columns
    assert "VALUE" not in priority_subcatchments.geodata.columns

    point_ids = sorted(priority_points.geodata["id"].astype(int).tolist())
    subcatchment_ids = sorted(priority_subcatchments.geodata["id"].astype(int).tolist())
    assert subcatchment_ids == point_ids
    _assert_subcatchment_sediment_balance(
        postprocess_obj, priority_subcatchments.geodata
    )

    # Both outputs are sorted from highest to lowest selection value.
    point_values = priority_points.geodata["source_val"].astype(float).tolist()
    assert point_values == sorted(point_values, reverse=True)
    subcatchment_values = (
        priority_subcatchments.geodata["source_val"].astype(float).tolist()
    )
    assert subcatchment_values == sorted(subcatchment_values, reverse=True)

    if approach == "n":
        for gdf in [priority_points.geodata, priority_subcatchments.geodata]:
            assert "perc" not in gdf.columns
            assert "cumperc" not in gdf.columns
        assert len(priority_points.geodata) == nmax
        assert len(priority_subcatchments.geodata) == nmax
        assert priority_points.geodata["id"].nunique() == nmax
        assert sorted(priority_points.geodata["id"].astype(int).tolist()) == list(
            range(1, nmax + 1)
        )
    else:
        assert len(priority_points.geodata) >= 1
        assert len(priority_subcatchments.geodata) >= 1
        # Every priority carries its own contribution, with `cumperc` its
        # running sum from highest to lowest selection value.
        perc = priority_points.geodata["perc"].astype(float)
        cumperc = priority_points.geodata["cumperc"].astype(float)
        assert not perc.isna().any()
        assert (perc > 0).all()
        np.testing.assert_allclose(cumperc, perc.cumsum())
        assert (cumperc <= 100 + 1e-9).all()
        for column in ["perc", "cumperc"]:
            np.testing.assert_allclose(
                priority_subcatchments.geodata[column].astype(float),
                priority_points.geodata[column].astype(float),
            )
        # Only the last selection round reaches the threshold: the points of
        # earlier rounds (with a higher selection value) stay below it.
        source_val = priority_points.geodata["source_val"].astype(float)
        assert cumperc.iloc[-1] >= float(threshold)
        assert (cumperc[source_val > source_val.iloc[-1]] < float(threshold)).all()


def test_identify_priority_areas_sedi_out_percentage_not_supported(postprocess_obj):
    """Test that approach "percentage" is rejected for source "sedi_out".

    Parameters
    ----------
    postprocess_obj: pywatemsedem.postprocess.PostProcess
        Function-scoped PostProcess fixture configured on test data.
    """
    with pytest.raises(ValueError, match="only supports approach='n'"):
        postprocess_obj.identify_priority_areas(
            source="sedi_out", approach="percentage", threshold=10
        )


def test_summarize_model_input_rasters(postprocess_obj, caplog):
    """Test the summary computed with the model input rasters only."""
    df = postprocess_obj.summarize_model_input()
    assert "Could not compute: n_parcels_ntkerend" in caplog.text
    assert "n_grass_strips (requires vct_grass_strips)" in caplog.text

    pixel_area_ha = postprocess_obj.rp.resolution**2 / 10000.0
    arr_mask = postprocess_obj.modelinput.mask.arr == 1
    arr_landuse = postprocess_obj.modelinput.compositelanduse.arr[arr_mask]
    arr_parcels = arr_landuse[arr_landuse > 0]

    row = df.set_index("statistic")["value"]
    np.testing.assert_allclose(row["catchment_area"], arr_mask.sum() * pixel_area_ha)
    assert row["n_parcels"] == np.unique(arr_parcels).size
    np.testing.assert_allclose(row["parcel_area"], arr_parcels.size * pixel_area_ha)
    np.testing.assert_allclose(
        row["rel_parcel_area"], row["parcel_area"] / row["catchment_area"] * 100
    )
    for column, value in [
        ("grass_strip_area", -6),
        ("river_area", -1),
        ("infrastructure_area", -2),
        ("forest_area", -3),
        ("meadow_area", -4),
        ("open_water_area", -5),
    ]:
        np.testing.assert_allclose(
            row[column], (arr_landuse == value).sum() * pixel_area_ha
        )
    # every pixel in the catchment has a landuse, so with the rasters only, the
    # relative areas sum up to 100 %
    assert (arr_landuse != 0).all()
    rel_columns = [c for c in row.index if c.startswith("rel_")]
    assert len(rel_columns) == 7
    np.testing.assert_allclose(row[rel_columns].sum(), 100.0)
    # ktc and C-factor per landuse, without nodata and the ktc value 9999
    arr_landuse_full = postprocess_obj.modelinput.compositelanduse.arr
    for name, raster, excluded in [
        ("ktc", postprocess_obj.modelinput.ktc, [9999]),
        ("cfactor", postprocess_obj.modelinput.cfactor, []),
    ]:
        arr = raster.arr.astype(np.float64)
        valid = arr_mask & (arr != raster.rp.nodata) & ~np.isin(arr, excluded)
        for landuse, selection in [
            ("parcels", arr_landuse_full > 0),
            ("grass_strips", arr_landuse_full == -6),
        ]:
            values = arr[valid & selection]
            assert values.size > 0
            np.testing.assert_allclose(
                row[f"mean_{name}_{landuse}"], values.mean(), rtol=1e-6
            )
            np.testing.assert_allclose(
                row[f"std_{name}_{landuse}"], values.std(), rtol=1e-6
            )
    # grass strips have a lower C-factor than the parcels
    assert row["mean_cfactor_grass_strips"] < row["mean_cfactor_parcels"]
    # units: area in ha, relative area in %, ktc in m, counts and C-factor
    # without unit
    units = df.set_index("statistic")["unit"]
    assert units["catchment_area"] == "ha"
    assert units["rel_parcel_area"] == "%"
    assert units["n_parcels"] == "-"
    assert units["mean_ktc_parcels"] == "m"
    assert units["std_cfactor_grass_strips"] == "-"
    assert set(units) == {"ha", "%", "m", "-"}
    assert np.isnan(row["n_parcels_ntkerend"])
    assert np.isnan(row["n_grass_strips"])

    df_file = pd.read_csv(
        postprocess_obj.postprocessing_folder / "model_input_summary.csv"
    )
    pd.testing.assert_frame_equal(df_file, df, check_dtype=False)


def test_summarize_model_input_no_grass_strip_pixels(postprocess_obj):
    """Test the ktc and C-factor statistics are NaN without grass strip pixels."""
    arr_mask = postprocess_obj.modelinput.mask.arr == 1
    arr_landuse = postprocess_obj.modelinput.compositelanduse.arr.copy()
    arr_landuse[arr_landuse == -6] = -4
    rows = dict(
        (name, value)
        for name, value, _ in _landuse_raster_stats_with(
            postprocess_obj, arr_landuse, arr_mask
        )
    )
    for name in ["ktc", "cfactor"]:
        assert np.isnan(rows[f"mean_{name}_grass_strips"])
        assert np.isnan(rows[f"std_{name}_grass_strips"])
        assert np.isfinite(rows[f"mean_{name}_parcels"])


def _landuse_raster_stats_with(postprocess_obj, arr_landuse, arr_mask):
    """Compute :meth:`PostProcess._landuse_raster_stats` with another landuse."""
    compositelanduse = postprocess_obj.modelinput.compositelanduse
    original = compositelanduse.arr
    compositelanduse.arr = arr_landuse
    try:
        return postprocess_obj._landuse_raster_stats(arr_mask)
    finally:
        compositelanduse.arr = original


def test_summarize_model_input_vectors(postprocess_obj, tmp_path, caplog):
    """Test the summary computed with parcels and grass strips vectors."""
    gdf_parcels = gpd.read_file(scenario_data.parcels)
    gdf_parcels["ntkerend"] = np.nan
    gdf_parcels.loc[gdf_parcels.index[:10], "ntkerend"] = 1
    vct_parcels = tmp_path / "parcels_ntkerend.shp"
    gdf_parcels.to_file(vct_parcels)

    df = postprocess_obj.summarize_model_input(
        vct_parcels=vct_parcels, vct_grass_strips=scenario_data.grass_strips
    )
    assert "Could not compute" not in caplog.text

    # only the agricultural parcels (LANDUSE -9999) inside the catchment count
    catchment = postprocess_obj.modelinput.vct_mask.geodata
    gdf_parcels = gpd.clip(gdf_parcels, catchment)
    gdf_parcels = gdf_parcels[
        (gdf_parcels["LANDUSE"] == -9999) & (gdf_parcels.area > 0)
    ]
    gdf_grass_strips = gpd.clip(gpd.read_file(scenario_data.grass_strips), catchment)
    gdf_grass_strips = gdf_grass_strips[gdf_grass_strips.area > 0]

    row = df.set_index("statistic")["value"]
    assert row["n_parcels"] == len(gdf_parcels)
    np.testing.assert_allclose(row["parcel_area"], gdf_parcels.area.sum() / 10000)
    np.testing.assert_allclose(
        row["rel_parcel_area"], row["parcel_area"] / row["catchment_area"] * 100
    )
    assert row["n_parcels_ntkerend"] == (gdf_parcels["ntkerend"] == 1).sum()
    assert row["n_grass_strips"] == len(gdf_grass_strips)
    np.testing.assert_allclose(
        row["grass_strip_area"], gdf_grass_strips.area.sum() / 10000
    )


def test_summarize_model_input_no_ntkerend(postprocess_obj, caplog):
    """Test the warning when the parcels vector holds no 'ntkerend' column.

    The warning is logged on every call, also when it is repeated.
    """
    postprocess_obj.vct_grass_strips = _copy_shapefile(
        scenario_data.grass_strips, postprocess_obj.postprocessing_folder
    )
    for _ in range(2):
        df = postprocess_obj.summarize_model_input(vct_parcels=scenario_data.parcels)
    assert caplog.text.count("'ntkerend' not in vct_parcels") == 2

    row = df.set_index("statistic")["value"]
    assert np.isnan(row["n_parcels_ntkerend"])
    assert row["n_grass_strips"] > 0
