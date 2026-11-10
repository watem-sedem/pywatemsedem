import logging
import shutil
import tempfile
import warnings
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

from pywatemsedem.catchment import Catchment
from pywatemsedem.geo.factory import Factory
from pywatemsedem.geo.rasters import RasterMemory
from pywatemsedem.geo.utils import (
    create_filename,
    load_raster,
    raster_array_to_pandas_dataframe,
    raster_dataframe_to_arr,
    write_arr_as_rst,
)
from pywatemsedem.grasstrips import estimate_ste
from pywatemsedem.io.modelinput import Modelinput
from pywatemsedem.io.modeloutput import (
    Modeloutput,
    define_subcatchments_saga,
    make_routing_vct_saga,
)
from pywatemsedem.valid import (
    valid_routing_sedi_out_vector,
)

logger = logging.getLogger(__name__)


class PostProcess(Factory):
    """Initialisation of the postprocess class.

    This class is used to process output data layers of data processing
    pywatemsedem.

    Parameters
    ----------
    ini: str or pathlib.Path
        Path to the WaTEM/SEDEM inifile (``modelinput/inifile.ini``).
    postprocessing_folder: str or pathlib.Path
        Folder to which postprocessing results are written.
    epsg: int, default 31370
        EPSG code.
    year: int, optional
        Simulation year, used only by legacy filename methods.


    Examples
    --------
    >>> from pywatemsedem.postprocess import PostProcess
    >>> ini = r"molenbeek/scenario_1/modelinput/inifile.ini"
    >>> pp = PostProcess(ini, r"molenbeek/scenario_1/postprocessing", 31370)
    >>> pp.make_routing_vct()

    """

    def __init__(self, ini, postprocessing_folder, epsg):
        """Initialise the PostProcess instance.

        Parameters
        ----------
        ini : str or pathlib.Path
            Path to the WaTEM/SEDEM inifile.
        postprocessing_folder : str or pathlib.Path
            Folder to which postprocessing results are written.
        epsg : int
            EPSG code for the coordinate reference system.
        """

        # DATA
        self._routing_non_river = None
        self._routing_river = None
        self._routing_non_sinks = None
        self._routing_pits = None
        self._vct_routing_pits = None
        self._vct_routing = None
        self._vct_routing_missing = None
        self._vct_routing_non_river = None
        self._vct_routing_river = None
        self._vct_routing_non_sinks = None
        self._vct_routing_outside_catchment = None
        self._vct_sedi_export = None
        self._vct_river = None
        self._vct_sedi_export_segments = None
        self._vct_sewer_in = None
        self._vct_sinks = None
        self._erosion = None
        self._deposition = None
        self._sedi_out_cumulative = None
        self._subcatchment_cache = {}
        self._vct_grass_strips = None
        self._vct_poi = None
        self._vct_buffers = None
        self._vct_priority_subcatchments = None
        self._vct_priority_points = None

        # general
        self.ini = Path(ini)

        self.postprocessing_folder = Path(postprocessing_folder)
        self.postprocessing_folder.mkdir(parents=True, exist_ok=True)

        # Build modelinput/modeloutput
        self.modelinput = Modelinput(self.ini, epsg)
        self.modeloutput = Modeloutput(self.ini, epsg)

        super().__init__(
            self.modelinput.rp.resolution,
            epsg,
            self.modelinput.rp.nodata,
            self.postprocessing_folder,
        )

        # Set rp AFTER super().__init__() since Factory.__init__ resets self._rp
        self.rp = self.modelinput.rp

    @property
    def epsg(self):
        """EPSG code (proxy to ``self.rp.epsg``)."""
        return self.rp.epsg

    def _workflow_subdir(self, workflow):
        """Return (and create) a dedicated workflow folder in postprocessing."""
        workflow_map = {
            "poi": "poi",
            "buffers": "buffers",
            "grass_strips": "grass_strips",
            "priority": "priority_subcatchments",
        }
        dirname = workflow_map.get(str(workflow), str(workflow))
        out_dir = self.postprocessing_folder / dirname
        out_dir.mkdir(parents=True, exist_ok=True)
        return out_dir

    def _set_vector_from_input(
        self,
        vector_input,
        attr_name,
        geometry_type,
        field_name,
        init_subcatchments=False,
        ensure_internal_id=True,
    ):
        """Create a vector object from a path and store it on this instance.

        Parameters
        ----------
        vector_input : str or pathlib.Path
            File path to an existing vector shapefile.
        attr_name : str
            Attribute name on self to store the vector object.
        geometry_type : str
            Geometry type of the vector (``"Point"``, ``"LineString"`` or
            ``"Polygon"``).
        field_name : str
            Field name used in error messages.
        init_subcatchments : bool, default False
            If ``True``, initialise ``vct_subcatchments`` to ``None``.
        ensure_internal_id : bool, default True
            If ``True``, ensure an integer ``id`` column exists on the
            vector object.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path

        if not isinstance(vector_input, (str, Path)):
            msg = f"'{field_name}' must be set with a path (str or pathlib.Path)."
            raise TypeError(msg)

        vector_obj = self.vector_factory(
            Path(vector_input),
            geometry_type,
            flag_clip=False,
        )
        if ensure_internal_id:
            self._ensure_vector_id_column(vector_obj)

        if init_subcatchments:
            vector_obj.vct_subcatchments = None

        setattr(self, attr_name, vector_obj)

        self._attach_vector_plot(vector_obj)

    def _ensure_id_column_on_gdf(self, gdf):
        """Ensure a GeoDataFrame has an integer ``id`` column.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            Input GeoDataFrame to check and potentially modify.

        Returns
        -------
        tuple
            ``(modified_gdf, changed)`` where ``changed`` indicates whether
            the ``id`` column was added.
        """
        if "id" in gdf.columns:
            return gdf, False

        gdf = gdf.copy()
        if gdf.empty:
            gdf["id"] = pd.Series(dtype=np.int64)
        else:
            gdf["id"] = np.arange(1, len(gdf) + 1, dtype=np.int64)
        return gdf, True

    def _ensure_vector_id_column(self, vector_obj, persist=True):
        """Ensure an in-memory vector object always exposes an ``id`` column.

        Parameters
        ----------
        vector_obj : object
            Vector object with a ``geodata`` GeoDataFrame attribute.
        persist : bool, default True
            If ``True`` and the ``id`` column was added, write the updated
            vector to disk.
        """
        if vector_obj is None or not hasattr(vector_obj, "geodata"):
            return

        gdf = vector_obj.geodata
        if gdf is None:
            return

        gdf, changed = self._ensure_id_column_on_gdf(gdf)
        vector_obj.geodata = gdf

        if changed and persist and hasattr(vector_obj, "file_path") and not gdf.empty:
            vector_path = Path(vector_obj.file_path)
            self._unlink_vector_dataset(vector_path)
            gdf.to_file(vector_path, spatial_index="YES")

    @property
    def routing_non_river(self):
        """Return the routing table without river routing."""
        if self._routing_non_river is None:
            self.remove_river_routing()
        return self._routing_non_river

    def remove_river_routing(self):
        """Remove river routing from routing file."""

        # Identify the rows and columns of the routing file
        # that are river routing (lnduSource == -1)
        rows, cols = np.where(self.modelinput.compositelanduse.arr == -1)
        river_coords = list(
            zip(rows + 1, cols + 1)
        )  # +1 as routing file is 1-based and not 0-based

        # Remove these rows and columns from the routing file
        df = self.modeloutput.routing.copy()
        to_remove = set(river_coords)
        df_filtered = df[~df[["row", "col"]].apply(tuple, axis=1).isin(to_remove)]

        self._routing_non_river = df_filtered.copy()

        # Save the filtered routing file
        self._routing_non_river.file_path = (
            self.postprocessing_folder / "routing_non_river.txt"
        )
        self._routing_non_river.to_csv(
            self._routing_non_river.file_path,
            sep="\t",
            index=False,
        )

    @property
    def routing_river(self):
        """Return the routing table with only river routing."""
        if self._routing_river is None:
            self.keep_river_routing()
        return self._routing_river

    def keep_river_routing(self):
        """Keep only river routing from routing file."""

        rows, cols = np.where(self.modelinput.compositelanduse.arr == -1)
        river_coords = list(
            zip(rows + 1, cols + 1)
        )  # +1 as routing file is 1-based and not 0-based

        df = self.modeloutput.routing.copy()
        to_keep = set(river_coords)
        df_filtered = df[df[["row", "col"]].apply(tuple, axis=1).isin(to_keep)]

        self._routing_river = df_filtered.copy()

        self._routing_river.file_path = self.postprocessing_folder / "routing_river.txt"
        self._routing_river.to_csv(
            self._routing_river.file_path,
            sep="\t",
            index=False,
        )

    @property
    def routing_non_sinks(self):
        """Return the routing table without river or sewer routing."""
        if self._routing_non_sinks is None:
            self.remove_sink_routing()
        return self._routing_non_sinks

    def remove_sink_routing(self):
        """Remove river and sewer routing from routing file.

        Sediment that reaches a river or a sewer pixel does not continue
        draining onward from there, so both are treated as sinks: routing
        rows sourced from either are removed, on top of what
        :meth:`remove_river_routing` already removes.
        """
        # Identify the rows and columns of the routing file that are river
        # routing (lnduSource == -1).
        rows, cols = np.where(self.modelinput.compositelanduse.arr == -1)
        river_coords = set(zip(rows + 1, cols + 1))

        # Identify the rows and columns of the routing file that are sewer
        # routing (non-zero, valid sewer_in cells).
        arr_sewer_in = self.modeloutput.sewer_in.arr
        nodata = self.rp.nodata
        if pd.isna(nodata):
            sewer_mask = ~np.isnan(arr_sewer_in) & (arr_sewer_in != 0)
        else:
            sewer_mask = (arr_sewer_in != nodata) & (arr_sewer_in != 0)
        sewer_rows, sewer_cols = np.where(sewer_mask)
        sewer_coords = set(zip(sewer_rows + 1, sewer_cols + 1))

        # Remove these rows and columns from the routing file
        df = self.modeloutput.routing.copy()
        to_remove = river_coords | sewer_coords
        df_filtered = df[~df[["row", "col"]].apply(tuple, axis=1).isin(to_remove)]

        self._routing_non_sinks = df_filtered.copy()

        self._routing_non_sinks.file_path = (
            self.postprocessing_folder / "routing_non_sinks.txt"
        )
        self._routing_non_sinks.to_csv(
            self._routing_non_sinks.file_path,
            sep="\t",
            index=False,
        )

    @property
    def routing_pits(self):
        """Return the routing pits raster.

        If the raster does not exist yet, it is created via
        :meth:`make_routing_pits`. If the routing has no pits, no raster is
        generated and ``None`` is returned.
        """
        if self._routing_pits is None:
            rst_out = self.make_routing_pits()
            if rst_out is None:
                return None
            self.routing_pits = rst_out
        return self._routing_pits

    @routing_pits.setter
    def routing_pits(self, raster):
        """Set the routing pits raster.

        Parameters
        ----------
        raster: pathlib.Path or str
            Path to an existing routing pits raster.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path
        self._routing_pits = self.raster_factory(raster, flag_mask=False)

    def make_routing_pits(self):
        """Make a raster with the pits in the routing.

        A pit is a pixel in the model domain that is not the source of any
        routing arrow in ``self.modeloutput.routing``: the water and sediment
        flowing into a pit do not drain onward. River pixels, sewer pixels
        (non-zero ``self.modeloutput.sewer_in``) and outlet pixels
        (``self.modelinput.outlet``, if available) are sinks by design and are
        not considered as pits.

        Every pit gets a unique id, ordered from the highest to the lowest
        incoming sediment (``self.modeloutput.sedi_in``): id 1 is the pit
        receiving most sediment. Other pixels in the model domain are zero,
        pixels outside the model domain are nodata. The raster is written to
        ``routing_pits.rst`` in ``self.postprocessing_folder``. As the raster
        holds an id per pit, it can be used directly as elements in
        :meth:`calculate_sediment_balance`.

        Returns
        -------
        rst_out: pathlib.Path or None
            Path to the created routing pits raster, None if the routing has
            no pits.
        """
        nodata = self.rp.nodata
        arr_mask = self.modelinput.mask.arr
        if pd.isna(nodata):
            in_domain = ~np.isnan(arr_mask)
        else:
            in_domain = arr_mask != nodata

        # pixels that are the source of a routing arrow (routing is 1-based)
        df_routing = self.modeloutput.routing
        source_rows = df_routing["row"].to_numpy() - 1
        source_cols = df_routing["col"].to_numpy() - 1
        is_source = np.zeros(arr_mask.shape, dtype=bool)
        is_source[source_rows, source_cols] = True

        # river, sewer and outlet pixels are sinks by design
        is_sink = self.modelinput.compositelanduse.arr == -1
        arr_sewer_in = self.modeloutput.sewer_in.arr
        if pd.isna(nodata):
            is_sink |= ~np.isnan(arr_sewer_in) & (arr_sewer_in != 0)
        else:
            is_sink |= (arr_sewer_in != nodata) & (arr_sewer_in != 0)
        try:
            is_sink |= self.modelinput.outlet.arr == 1
        except OSError:
            logger.info("No outlet raster available, outlets are not excluded.")

        is_pit = in_domain & ~is_source & ~is_sink
        n_pits = int(is_pit.sum())
        if n_pits == 0:
            logger.warning("No pits found in the routing, no raster generated.")
            return None
        logger.info(f"{n_pits} pits found in the routing.")

        # number the pits from the highest to the lowest incoming sediment
        rows, cols = np.nonzero(is_pit)
        arr_sedi_in = _raster_values(self.modeloutput.sedi_in.arr, nodata)
        order = np.argsort(-arr_sedi_in[rows, cols], kind="stable")
        arr = np.where(in_domain, 0, nodata).astype(np.int32)
        arr[rows[order], cols[order]] = np.arange(1, n_pits + 1)

        rst_out = self.postprocessing_folder / "routing_pits.rst"
        write_arr_as_rst(arr, rst_out, "int32", self.rp.rasterio_profile)
        return rst_out

    @property
    def vct_routing_pits(self):
        """Return the routing pits point vector object.

        If the vector does not exist yet, it is created via
        :meth:`make_routing_pits_vct`. If the routing has no pits (see
        :attr:`routing_pits`), no vector is generated and ``None`` is returned.
        The subcatchment of every pit can be delineated with
        ``identify_subcatchments("vct_routing_pits")``.
        """
        if self._vct_routing_pits is None:
            vct_out = self.make_routing_pits_vct()
            if vct_out is None:
                return None
            self.vct_routing_pits = vct_out
        return self._vct_routing_pits

    @vct_routing_pits.setter
    def vct_routing_pits(self, vector_input):
        """Set the routing pits vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing routing pits vector shapefile. The file is
            loaded via :meth:`vector_factory` so the result exposes
            ``.file_path`` and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_routing_pits",
            "Point",
            "vct_routing_pits",
            init_subcatchments=True,
        )

    def make_routing_pits_vct(self):
        """Make a point vector file of the routing pits.

        Every pit of :attr:`routing_pits` becomes a point at the pixel centre
        (see :func:`pywatemsedem.geo.rasters.AbstractRaster.to_points`) with
        the pit ``id``, the 1-based ``row`` and ``col`` of the pixel and the
        incoming sediment ``sedi_in`` (kg), ordered by ``id`` (from the highest
        to the lowest incoming sediment).

        Returns
        -------
        vct_out: pathlib.Path or None
            Path to the created routing pits vector shapefile, None if the
            routing has no pits.
        """
        if self.routing_pits is None:
            return None
        gdf = self.routing_pits.to_points(column="id")
        arr_sedi_in = _raster_values(self.modeloutput.sedi_in.arr, self.rp.nodata)
        gdf["sedi_in"] = arr_sedi_in[gdf["row"] - 1, gdf["col"] - 1]
        gdf = gdf.sort_values("id").reset_index(drop=True)

        vct_out = self.postprocessing_folder / "routing_pits.shp"
        self._unlink_vector_dataset(vct_out)
        gdf.to_file(vct_out, spatial_index="YES")
        return vct_out

    @property
    def vct_routing(self):
        """Return the routing vector object.

        If the routing vector does not exist yet, it is created with default
        settings (full extent, no tile selection, no tag) via
        :meth:`make_routing_vct`.
        """
        if self._vct_routing is None:
            self.vct_routing = self.make_routing_vct()
        return self._vct_routing

    @vct_routing.setter
    def vct_routing(self, vector_input):
        """Set the routing vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing routing vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_routing",
            "LineString",
            "vct_routing",
        )

    def _finalize_routing_vct(self, file_path):
        """Couple ``sedi_out`` onto a freshly SAGA-written routing vector.

        Reads the SAGA output once via :func:`couple_sedi_out_routing`
        (which also resolves the CRS, so no separate read/set_crs/write
        round-trip is needed beforehand), and writes the enriched result
        back once.

        Parameters
        ----------
        file_path : pathlib.Path
            Routing vector file path, as just written by
            :func:`pywatemsedem.io.modeloutput.make_routing_vct_saga`.

        Returns
        -------
        pathlib.Path
            Same ``file_path``, now enriched with ``sedi_out`` and a
            resolved CRS.
        """
        gdf = couple_sedi_out_routing(
            file_path,
            self.modeloutput.sedi_out.file_path,
            self.epsg,
        )
        gdf.to_file(file_path)
        return file_path

    def make_routing_vct(self, extent=None, tile_number=None, tag=""):
        """Make a routing vector file based on routingfile

        Sediment output values from ``modeloutput.sedi_out`` are coupled
        to each routing line via :func:`couple_sedi_out_routing`, adding the
        ``sedi_out`` column (sediment carried by this specific arrow).

        Parameters
        ----------
        extent: list
            list holding value of extent to consider, xmin,ymin,xmax,ymax
        tile_number: int
            id of tile
        tag: str
            tag to add to filename

        Returns
        -------
        file_path: pathlib.Path
            Path to the created routing vector shapefile.
        """
        file_path = self.postprocessing_folder / (
            self.modeloutput.routing.file_path.stem + tag + ".shp"
        )

        make_routing_vct_saga(
            self.modeloutput.routing.file_path,
            self.modelinput.compositelanduse.file_path,
            file_path,
            self.rp.gdal_profile,
            extent=extent,
            tile_number=tile_number,
        )

        return self._finalize_routing_vct(file_path)

    @property
    def vct_routing_missing(self):
        """Return the routing missing vector object.

        If the routing missing vector does not exist yet, it is created with default
        settings (full extent, no tile selection, no tag) via
        :meth:`make_routing_missing_vct`.

        If the underlying ``routing_missing`` table has no rows, no vector is
        generated and ``None`` is returned.
        """
        if self._vct_routing_missing is None:
            if self.modeloutput.routing_missing.empty:
                logger.warning(
                    "routing_missing table has no lines, no vector generated."
                )
                return None
            self.vct_routing_missing = self.make_routing_missing_vct()
        return self._vct_routing_missing

    @vct_routing_missing.setter
    def vct_routing_missing(self, vector_input):
        """Set the routing missing vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing routing missing vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata`.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_routing_missing",
            "LineString",
            "vct_routing_missing",
        )

    def make_routing_missing_vct(self, extent=None, tile_number=None, tag=""):
        """Make a routing missing vector file based on routing missing file

        Same column enrichment as :meth:`make_routing_vct`: a per-arrow
        ``sedi_out`` column derived from ``modeloutput.sedi_out``.

        Parameters
        ----------
        extent: list
            list holding value of extent to consider, xmin,ymin,xmax,ymax
        tile_number: int
            id of tile
        tag: str
            tag to add to filename

        Returns
        -------
        file_path: pathlib.Path
            Path to the created routing missing vector shapefile.
        """
        file_path = self.postprocessing_folder / (
            self.modeloutput.routing_missing.file_path.stem + tag + ".shp"
        )

        make_routing_vct_saga(
            self.modeloutput.routing_missing.file_path,
            self.modelinput.compositelanduse.file_path,
            file_path,
            self.rp.gdal_profile,
            extent=extent,
            tile_number=tile_number,
        )

        return self._finalize_routing_vct(file_path)

    @property
    def vct_routing_non_river(self):
        """Return the non-river routing vector object.

        If the vector does not exist yet, it is created via
        :meth:`make_routing_non_river_vct`.
        """
        if self._vct_routing_non_river is None:
            self.vct_routing_non_river = self.make_routing_non_river_vct()
        return self._vct_routing_non_river

    @vct_routing_non_river.setter
    def vct_routing_non_river(self, vector_input):
        """Set the non-river routing vector object from a file path."""
        self._set_vector_from_input(
            vector_input,
            "_vct_routing_non_river",
            "LineString",
            "vct_routing_non_river",
        )

    def make_routing_non_river_vct(self, extent=None, tile_number=None, tag=""):
        """Make a routing vector file that excludes river routing.

        Uses :attr:`routing_non_river` as input. Sediment output values from
        ``modeloutput.sedi_out`` are coupled to each routing line via
        :func:`couple_sedi_out_routing`, adding the ``sedi_out`` column.

        Parameters
        ----------
        extent: list
            list holding value of extent to consider, xmin,ymin,xmax,ymax
        tile_number: int
            id of tile
        tag: str
            tag to add to filename

        Returns
        -------
        file_path: pathlib.Path
            Path to the created routing vector shapefile.
        """
        txt_routing = self.routing_non_river.file_path
        file_path = self.postprocessing_folder / (txt_routing.stem + tag + ".shp")

        make_routing_vct_saga(
            txt_routing,
            self.modelinput.compositelanduse.file_path,
            file_path,
            self.rp.gdal_profile,
            extent=extent,
            tile_number=tile_number,
        )

        return self._finalize_routing_vct(file_path)

    @property
    def vct_routing_non_sinks(self):
        """Return the non-sinks (non-river, non-sewer) routing vector object.

        If the vector does not exist yet, it is created via
        :meth:`make_routing_non_sinks_vct`.
        """
        if self._vct_routing_non_sinks is None:
            self.vct_routing_non_sinks = self.make_routing_non_sinks_vct()
        return self._vct_routing_non_sinks

    @vct_routing_non_sinks.setter
    def vct_routing_non_sinks(self, vector_input):
        """Set the non-sinks routing vector object from a file path."""
        self._set_vector_from_input(
            vector_input,
            "_vct_routing_non_sinks",
            "LineString",
            "vct_routing_non_sinks",
        )

    def make_routing_non_sinks_vct(self, extent=None, tile_number=None, tag=""):
        """Make a routing vector file that excludes river and sewer routing.

        Uses :attr:`routing_non_sinks` as input. Sediment output values from
        ``modeloutput.sedi_out`` are coupled to each routing line via
        :func:`couple_sedi_out_routing`, adding the ``sedi_out`` column.

        Parameters
        ----------
        extent: list
            list holding value of extent to consider, xmin,ymin,xmax,ymax
        tile_number: int
            id of tile
        tag: str
            tag to add to filename

        Returns
        -------
        file_path: pathlib.Path
            Path to the created routing vector shapefile.
        """
        txt_routing = self.routing_non_sinks.file_path
        file_path = self.postprocessing_folder / (txt_routing.stem + tag + ".shp")

        make_routing_vct_saga(
            txt_routing,
            self.modelinput.compositelanduse.file_path,
            file_path,
            self.rp.gdal_profile,
            extent=extent,
            tile_number=tile_number,
        )

        return self._finalize_routing_vct(file_path)

    @property
    def vct_routing_river(self):
        """Return the river-only routing vector object.

        If the vector does not exist yet, it is created via
        :meth:`make_routing_river_vct`.
        """
        if self._vct_routing_river is None:
            self.vct_routing_river = self.make_routing_river_vct()
        return self._vct_routing_river

    @vct_routing_river.setter
    def vct_routing_river(self, vector_input):
        """Set the river-only routing vector object from a file path."""
        self._set_vector_from_input(
            vector_input,
            "_vct_routing_river",
            "LineString",
            "vct_routing_river",
        )

    def make_routing_river_vct(self, extent=None, tile_number=None, tag=""):
        """Make a routing vector file that contains only river routing.

        Uses :attr:`routing_river` as input. Sediment output values from
        ``modeloutput.sedi_out`` are coupled to each routing line via
        :func:`couple_sedi_out_routing`, adding the ``sedi_out`` column.

        Parameters
        ----------
        extent: list
            list holding value of extent to consider, xmin,ymin,xmax,ymax
        tile_number: int
            id of tile
        tag: str
            tag to add to filename

        Returns
        -------
        file_path: pathlib.Path
            Path to the created routing vector shapefile.
        """
        txt_routing = self.routing_river.file_path
        file_path = self.postprocessing_folder / (txt_routing.stem + tag + ".shp")

        make_routing_vct_saga(
            txt_routing,
            self.modelinput.compositelanduse.file_path,
            file_path,
            self.rp.gdal_profile,
            extent=extent,
            tile_number=tile_number,
        )

        return self._finalize_routing_vct(file_path)

    @property
    def vct_routing_outside_catchment(self):
        """Return the vector of routing arrows leaving the catchment.

        If the vector does not exist yet, it is created via
        :meth:`select_routing_to_outside_catchment`.
        """
        if self._vct_routing_outside_catchment is None:
            self.vct_routing_outside_catchment = (
                self.select_routing_to_outside_catchment()
            )
        return self._vct_routing_outside_catchment

    @vct_routing_outside_catchment.setter
    def vct_routing_outside_catchment(self, vector_input):
        """Set the routing-outside-catchment vector object from a file path."""
        self._set_vector_from_input(
            vector_input,
            "_vct_routing_outside_catchment",
            "LineString",
            "vct_routing_outside_catchment",
        )

    def select_routing_to_outside_catchment(self):
        """Select the routing arrows that leave the catchment (``lnduTarg == 0``).

        Uses :attr:`vct_routing` as input, so it must already have
        ``sedi_out`` (and ``lnduTarg``) coupled onto it.

        Returns
        -------
        file_path: pathlib.Path
            Path to the created routing-outside-catchment vector shapefile.
        """
        valid_routing_sedi_out_vector(self)

        logger.info("Determining routing out of the catchment...")

        file_path = self.postprocessing_folder / "routing_outside_catchment.shp"
        if not file_path.exists():
            gdf_routing = self.vct_routing.geodata
            gdf_routing_outside = gdf_routing[gdf_routing["lnduTarg"] == 0]
            gdf_routing_outside.to_file(file_path, spatial_index="YES")

        return file_path

    @property
    def vct_sedi_export(self):
        """Return the sedi_export vector file path.

        If the sedi_export vector does not exist yet, it is created via
        :meth:`make_sedi_export_vct`.
        """
        if self._vct_sedi_export is None:
            self.vct_sedi_export = self.make_sedi_export_vct()
        return self._vct_sedi_export

    @vct_sedi_export.setter
    def vct_sedi_export(self, vector_input):
        """Set the sedi_export vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing sedi_export vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_sedi_export",
            "Point",
            "vct_sedi_export",
        )

    def make_sedi_export_vct(self):
        """Make a sedi_export vector file from the raster.

        Returns
        -------
        file_path: pathlib.Path
            Path to the created sedi_export vector shapefile.
        """
        vct_out = (
            self.postprocessing_folder
            / f"{self.modeloutput.sedi_export.file_path.stem}.shp"
        )
        _convert_rst_sinks_to_vct(
            self.modeloutput.sedi_export, vct_out, "river", self.epsg
        )
        return vct_out

    @property
    def vct_river(self):
        """Return the river (line) vector object."""
        return self._vct_river

    @vct_river.setter
    def vct_river(self, vector_input):
        """Set the river vector object from a file path.

        Setting a new river resets :attr:`vct_sedi_export_segments`.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to the river (line) vector shapefile used to make the model
            input.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_river",
            "LineString",
            "vct_river",
            ensure_internal_id=False,
        )
        self._vct_sedi_export_segments = None

    @property
    def vct_sedi_export_segments(self):
        """Return the sedi_export per river segment (line) vector object.

        If the vector does not exist yet, it is created from :attr:`vct_river`
        via :meth:`make_sedi_export_segments_vct`.
        """
        if self._vct_sedi_export_segments is None:
            self.vct_sedi_export_segments = self.make_sedi_export_segments_vct()
        return self._vct_sedi_export_segments

    @vct_sedi_export_segments.setter
    def vct_sedi_export_segments(self, vector_input):
        """Set the sedi_export per river segment vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing sedi_export per river segment vector shapefile.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_sedi_export_segments",
            "LineString",
            "vct_sedi_export_segments",
        )

    def make_sedi_export_segments_vct(self):
        """Make a sedi_export vector file per river segment.

        The river segments are made from :attr:`vct_river` in the same way as
        the river segment raster of the model input (see
        :attr:`pywatemsedem.catchment.Catchment.vct_river`): the river lines are
        clipped to the catchment and topologized with SAGA-GIS
        (:func:`pywatemsedem.catchment.Catchment.topologize_river`), the
        segment id is the ``line_id`` of the topology. The sediment input in
        every river segment (``Total sediment segments.txt``, see
        :attr:`pywatemsedem.io.modeloutput.Modeloutput.total_sediment_segments`)
        is linked to these segments. The output holds the columns:

        - ``id``: river segment id
        - ``sediment``: sediment input in the segment (ton)
        - ``sed_per_m``: sediment input per meter segment length (ton/m)
        - ``type``, ``cumsum``, ``cumperc``: as in :meth:`make_sedi_export_vct`

        Segments without model output get no data values.

        Returns
        -------
        file_path: pathlib.Path
            Path to the created sedi_export per river segment shapefile.
        """
        if self.vct_river is None:
            msg = (
                "Set 'vct_river' before making the sediment export per river "
                "segment vector."
            )
            raise ValueError(msg)

        # make the river segments as for the model input
        vct_river_clipped = create_filename(".shp")
        vct_river_topology = create_filename(".shp")
        self.vector_factory(self.vct_river.file_path, "LineString").write(
            vct_river_clipped
        )
        Catchment.topologize_river(
            vct_river_clipped, vct_river_topology, self.modelinput.mask.file_path
        )
        gdf_segments = gpd.read_file(vct_river_topology)[["line_id", "geometry"]]
        gdf_segments = gdf_segments.rename(columns={"line_id": "id"})
        gdf_segments["id"] = gdf_segments["id"].astype(np.int64)
        self._unlink_vector_dataset(vct_river_clipped)
        self._unlink_vector_dataset(vct_river_topology)

        # convert from kg to tonnes
        sediment = np.round(
            self.modeloutput.total_sediment_segments["Sediment"] / 1000, 3
        ).rename("sediment")
        gdf_segments = gdf_segments.merge(
            sediment, left_on="id", right_index=True, how="left"
        )
        gdf_segments["sed_per_m"] = gdf_segments["sediment"] / gdf_segments.length
        gdf_segments["type"] = "river"
        gdf_segments = gdf_segments.sort_values("sediment", ascending=False)
        gdf_segments["cumsum"] = gdf_segments["sediment"].cumsum()
        gdf_segments["cumperc"] = (
            gdf_segments["cumsum"] / gdf_segments["sediment"].sum()
        ) * 100
        gdf_segments = gdf_segments.reset_index(drop=True)

        vct_out = self.postprocessing_folder / "SediExport_segments.shp"
        self._unlink_vector_dataset(vct_out)
        gdf_segments.to_file(vct_out, spatial_index="YES")
        return vct_out

    @property
    def vct_sewer_in(self):
        """Return the sewer_in vector file path.

        If the sewer_in vector does not exist yet, it is created via
        :meth:`make_sewer_in_vct`.
        """
        if self._vct_sewer_in is None:
            self.vct_sewer_in = self.make_sewer_in_vct()
        return self._vct_sewer_in

    @vct_sewer_in.setter
    def vct_sewer_in(self, vector_input):
        """Set the sewer_in vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing sewer_in vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_sewer_in",
            "Point",
            "vct_sewer_in",
        )

    def make_sewer_in_vct(self):
        """Make a sewer_in vector file from the raster.

        Returns
        -------
        file_path: pathlib.Path
            Path to the created sewer_in vector shapefile.
        """
        vct_out = (
            self.postprocessing_folder
            / f"{self.modeloutput.sewer_in.file_path.stem}.shp"
        )
        _convert_rst_sinks_to_vct(
            self.modeloutput.sewer_in, vct_out, "sewer", self.epsg
        )
        return vct_out

    @property
    def vct_sinks(self):
        """Return the sinks vector object.

        If the sinks vector does not exist yet, it is created via
        :meth:`merge_vct_sinks`.
        """
        if self._vct_sinks is None:
            self.merge_vct_sinks()
        return self._vct_sinks

    @vct_sinks.setter
    def vct_sinks(self, vector_input):
        """Set the sinks vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing sinks vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_sinks",
            "Point",
            "vct_sinks",
        )

    def merge_vct_sinks(self):
        """
        Merge sewer and river sink shapefiles into a single output shapefile.

        This method combines the features from ``vct_sewer_in`` and
        ``vct_sedi_export`` into one GeoDataFrame. The merged dataset is then:

        1. Sorted by the ``sediment`` field in descending order.
        2. Enriched with a cumulative sediment load column (``cumsum``).
        3. Enriched with a cumulative percentage column (``cumperc``).
        4. Written to a new shapefile in the post-processing folder.

        The output file is named:

        ``sinks.shp``

        Notes
        -----
        If either ``vct_sewer_in`` or ``vct_sedi_export`` is not available,
        no output file is created and a warning is logged.
        """
        if self.vct_sewer_in is None or self.vct_sedi_export is None:
            logger.error(
                "Cannot merge sinks: vct_sewer_in (%s) or "
                "vct_sedi_export (%s) is missing.",
                self.vct_sewer_in,
                self.vct_sedi_export,
            )
            return

        gdf_sinks = pd.concat(
            [
                self.vct_sewer_in.geodata,
                self.vct_sedi_export.geodata,
            ],
            ignore_index=True,
        )

        # Keep consistency with sink vector conversion: values below 0.001 ton
        # are considered near-zero and are excluded from sink outputs.
        gdf_sinks = gdf_sinks.loc[gdf_sinks["sediment"] >= 0.001].copy()

        if gdf_sinks.empty:
            logger.warning(
                "No sink features remain after filtering sediment < 0.001 ton."
            )
            return

        gdf_sinks = gdf_sinks.sort_values("sediment", ascending=False)
        gdf_sinks["cumsum"] = gdf_sinks["sediment"].cumsum()
        gdf_sinks["cumperc"] = (gdf_sinks["cumsum"] / gdf_sinks["sediment"].sum()) * 100

        gdf_sinks = gdf_sinks.reset_index(drop=True)

        vct_out = self.postprocessing_folder / "sinks.shp"

        gdf_sinks.to_file(vct_out, spatial_index="YES")

        self.vct_sinks = vct_out

    @property
    def vct_grass_strips(self):
        """Return the grass strips vector object."""
        return self._vct_grass_strips

    @vct_grass_strips.setter
    def vct_grass_strips(self, vector_input):
        """Set the grass strips vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing grass strips vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_grass_strips",
            "Polygon",
            "vct_grass_strips",
        )

        gdf_grass = self._vct_grass_strips.geodata.copy()
        if "NR" in gdf_grass.columns:
            if "id" in gdf_grass.columns:
                gdf_grass = gdf_grass.drop(columns=["id"])
            gdf_grass = gdf_grass.rename(columns={"NR": "id"})
            self._vct_grass_strips.geodata = gdf_grass

    def add_poi(
        self,
        x_coord,
        y_coord,
        id=1,
        filename="poi.shp",
        lonlat=False,
    ):
        """Add one or more points-of-interest (POI) to the PostProcess object.

        Parameters
        ----------
        x_coord: float or array-like
                        X coordinate(s) of one or more POIs.

                        - Default: interpreted in ``self.epsg``.
                        - If ``lonlat=True``: interpreted as decimal longitude(s)
                            in ``EPSG:4326``.
        y_coord: float or array-like
                        Y coordinate(s) of one or more POIs.

                        - Default: interpreted in ``self.epsg``.
                        - If ``lonlat=True``: interpreted as decimal latitude(s)
                            in ``EPSG:4326``.
        id: int or array-like, default 1
            Identifier(s) written to field ``id``.

            - For a single POI, pass an integer.
                        - For multiple POIs, pass a list/array with one id per
                            coordinate pair.
                        - If multiple POIs are given and ``id`` is a single integer,
              sequential ids are generated starting from that value.
        filename: str, default "poi.shp"
            Name of the POI vector written in the postprocessing folder.
        lonlat: bool, default False
            If ``True``, interpret coordinates as decimal longitude/latitude
            in ``EPSG:4326``. Otherwise, coordinates are interpreted in
            ``self.epsg``.

        Returns
        -------
        pathlib.Path
            File path of the written POI vector containing one or more POIs.
        """
        x_vals = np.atleast_1d(x_coord).astype(float)
        y_vals = np.atleast_1d(y_coord).astype(float)

        if x_vals.size != y_vals.size:
            msg = "'x_coord' and 'y_coord' must have the same number of values."
            raise ValueError(msg)

        npoi = x_vals.size

        if np.isscalar(id):
            poi_start = int(id)
            if npoi == 1:
                poi_ids = [poi_start]
            else:
                poi_ids = list(range(poi_start, poi_start + npoi))
        else:
            poi_ids = [int(i) for i in np.atleast_1d(id)]
            if len(poi_ids) != npoi:
                msg = (
                    "If 'id' is array-like, it must have the same length "
                    "as coordinates."
                )
                raise ValueError(msg)

        source_epsg = 4326 if lonlat else int(self.epsg)

        gdf_poi = gpd.GeoDataFrame(
            {"id": poi_ids},
            geometry=[
                shapely.geometry.Point(float(x), float(y))
                for x, y in zip(x_vals, y_vals)
            ],
            crs=f"EPSG:{source_epsg}",
        )

        if source_epsg != int(self.epsg):
            gdf_poi = gdf_poi.to_crs(epsg=int(self.epsg))

        mask_geodata = self.modelinput.vct_mask.geodata
        if hasattr(mask_geodata, "union_all"):
            catchment_geom = mask_geodata.union_all()
        else:
            catchment_geom = mask_geodata.unary_union
        outside_pois = []
        for pid, point in zip(poi_ids, gdf_poi.geometry):
            if not catchment_geom.covers(point):
                outside_pois.append((int(pid), float(point.x), float(point.y)))

        if outside_pois:
            bounds = self.modelinput.vct_mask.geodata.total_bounds
            outside_txt = "; ".join(
                [f"id={pid} at ({x:.3f}, {y:.3f})" for pid, x, y in outside_pois]
            )
            msg = (
                "POI coordinates must be inside the catchment mask. "
                f"Outside POI(s): {outside_txt}. "
                f"Catchment bounds in EPSG:{int(self.epsg)} are "
                f"(xmin={bounds[0]:.3f}, ymin={bounds[1]:.3f}, "
                f"xmax={bounds[2]:.3f}, ymax={bounds[3]:.3f})."
            )
            raise ValueError(msg)

        vct_poi = self.postprocessing_folder / Path(filename).name
        if vct_poi.suffix.lower() == ".shp":
            for suffix in [".shp", ".shx", ".dbf", ".prj", ".cpg"]:
                part = vct_poi.with_suffix(suffix)
                if part.exists():
                    part.unlink()
        elif vct_poi.exists():
            vct_poi.unlink()

        gdf_poi.to_file(vct_poi)
        self.vct_poi = vct_poi
        return vct_poi

    @property
    def vct_poi(self):
        """Return the point-of-interest vector object.

        If it does not exist yet, an error is raised.
        """
        if self._vct_poi is None:
            raise IOError("No POI vector available.")
        return self._vct_poi

    @vct_poi.setter
    def vct_poi(self, vector_input):
        """Set the point-of-interest vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing POI vector shapefile. The file is loaded via
            :meth:`vector_factory` so the result exposes ``.file_path`` and
            ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_poi",
            "Point",
            "vct_poi",
            init_subcatchments=True,
            ensure_internal_id=False,
        )

    @property
    def vct_priority_points(self):
        """Return the points-of-interest vector object.

        If it does not exist yet, an error is raised.
        """
        if self._vct_priority_points is None:
            raise IOError("No priority points-of-interest vector available.")
        return self._vct_priority_points

    @vct_priority_points.setter
    def vct_priority_points(self, vector_input):
        """Set the points-of-interest vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing POI vector shapefile. The file is loaded via
            :meth:`vector_factory` so the result exposes ``.file_path`` and
            ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_priority_points",
            "Point",
            "vct_priority_points",
            init_subcatchments=True,
            ensure_internal_id=False,
        )

    @property
    def vct_priority_subcatchments(self):
        """Return the priority subcatchments vector object.

        Primary storage is on ``vct_priority_points.vct_subcatchments``.
        This property is retained as a compatibility alias.
        """
        if (
            self._vct_priority_points is not None
            and getattr(self._vct_priority_points, "vct_subcatchments", None)
            is not None
        ):
            return self._vct_priority_points.vct_subcatchments

        if self._vct_priority_subcatchments is None:
            raise IOError("No priority subcatchments vector available.")
        return self._vct_priority_subcatchments

    @vct_priority_subcatchments.setter
    def vct_priority_subcatchments(self, vector_input):
        """Set the priority subcatchments vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing priority subcatchments vector shapefile. The file
            is loaded via :meth:`vector_factory` so the result exposes
            ``.file_path`` and ``.geodata``.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path

        if not isinstance(vector_input, (str, Path)):
            msg = (
                "'vct_priority_subcatchments' must be set with a path "
                "(str or pathlib.Path)."
            )
            raise TypeError(msg)

        self._vct_priority_subcatchments = self.vector_factory(
            Path(vector_input),
            "Polygon",
            flag_clip=False,
        )

        if self._vct_priority_points is not None:
            self._vct_priority_points.vct_subcatchments = (
                self._vct_priority_subcatchments
            )
            self._attach_subcatchments_plot(self._vct_priority_points)

    @property
    def vct_buffers(self):
        """Return the buffers vector object.

        If the buffers vector does not exist yet, it is created with default
        settings via :meth:`vectorize_modelinput_buffers`.
        """
        if self._vct_buffers is None:
            self.vectorize_modelinput_buffers()
        return self._vct_buffers

    @vct_buffers.setter
    def vct_buffers(self, vector_input):
        """Set the buffers vector object from a file path.

        Parameters
        ----------
        vector_input: pathlib.Path or str
            Path to an existing buffers vector shapefile. The file is loaded
            via :meth:`vector_factory` so the result exposes ``.file_path``
            and ``.geodata``.
        """
        self._set_vector_from_input(
            vector_input,
            "_vct_buffers",
            "Polygon",
            "vct_buffers",
            init_subcatchments=True,
        )

    def vectorize_modelinput_buffers(self, filename="buffers.shp"):
        """Create a buffers vector from ``modelinput.buffers``.

        Buffers are always derived by vectorizing
        ``self.modelinput.buffers.arr`` with nodata-aware masking.
        An ``id`` field is created and used as stable identifier for
        downstream subcatchment delineation.

        Parameters
        ----------
        filename: str, default "buffers.shp"
            Name of the output buffers vector in the postprocessing folder.

        Returns
        -------
        pathlib.Path
            File path of the written buffers vector.
        """
        from rasterio.features import shapes
        from shapely.geometry import shape

        buffers_obj = self.modelinput.buffers

        arr_buffers = np.asarray(buffers_obj.arr)
        nodata = self.rp.nodata

        if pd.isna(nodata):
            valid_mask = ~np.isnan(arr_buffers)
        else:
            valid_mask = arr_buffers != nodata
        valid_mask = valid_mask & (arr_buffers > 0)

        if not np.any(valid_mask):
            msg = "No positive buffer cells found in modelinput.buffers.arr."
            raise ValueError(msg)

        shape_generator = shapes(
            arr_buffers.astype(np.int32),
            mask=valid_mask,
            transform=self.rp.rasterio_profile["transform"],
        )
        records = [
            {"VALUE": int(value), "geometry": shape(geom)}
            for geom, value in shape_generator
            if int(value) > 0
        ]
        gdf_buffers = gpd.GeoDataFrame(records, geometry="geometry", crs=self.epsg)

        if gdf_buffers.crs is None:
            gdf_buffers = gdf_buffers.set_crs(self.epsg)
        else:
            gdf_buffers = gdf_buffers.to_crs(self.epsg)

        id_column = self._infer_polygon_id_column(gdf_buffers)
        if id_column is not None:
            gdf_buffers = gdf_buffers[gdf_buffers[id_column] > 0].copy()
            exid_offset = 2**14
            raw_ids = gdf_buffers[id_column].astype(int)
            gdf_buffers["id"] = np.where(
                raw_ids > exid_offset,
                raw_ids - exid_offset,
                raw_ids,
            ).astype(int)
            # Merge all polygon parts belonging to one logical buffer id.
            gdf_buffers = gdf_buffers[["id", "geometry"]].dissolve(
                by="id",
                as_index=False,
            )
        else:
            gdf_buffers = gdf_buffers.copy()
            gdf_buffers["id"] = np.arange(1, len(gdf_buffers) + 1)

        vct_buffers = self.postprocessing_folder / Path(filename).name
        self._unlink_vector_dataset(vct_buffers)
        gdf_buffers.to_file(vct_buffers, spatial_index="YES")

        self._set_vector_from_input(
            vct_buffers,
            "_vct_buffers",
            "Polygon",
            "vct_buffers",
            init_subcatchments=True,
            ensure_internal_id=False,
        )
        return vct_buffers

    def _infer_point_id_column(self, gdf, requested=None):
        """Infer a point id column from a point GeoDataFrame.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            Point GeoDataFrame to inspect.
        requested : str, optional
            Explicit column name to use. Must exist in ``gdf``.

        Returns
        -------
        str
            Name of the inferred or requested id column.

        Raises
        ------
        ValueError
            If ``requested`` is not found or no id column can be inferred.
        """
        if requested is not None:
            if requested not in gdf.columns:
                msg = f"Requested id_column '{requested}' not found in point vector."
                raise ValueError(msg)
            return requested

        for candidate in [
            "id",
            "ID",
            "target_id",
            "poi_id",
            "priority_id",
            "priority_i",
            "NR",
            "nr",
        ]:
            if candidate in gdf.columns:
                return candidate

        msg = "No id column found in point vector. Please provide 'id_column'."
        raise ValueError(msg)

    def _infer_polygon_id_column(self, gdf):
        """Infer an id column from a polygon GeoDataFrame.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            Polygon GeoDataFrame to inspect.

        Returns
        -------
        str or None
            Name of the inferred id column, or ``None`` if not found.
        """
        for candidate in ["id", "ID", "buffer_id", "NR", "nr", "VALUE"]:
            if candidate in gdf.columns:
                return candidate
        return None

    def _add_river_overlay(self, ax, river_color="#1f78b4"):
        """Plot river raster cells as a fixed-color overlay.

        Parameters
        ----------
        ax : matplotlib.axes.Axes
            Axes to plot on.
        river_color : str, default "#1f78b4"
            Hex color code for river cells.
        """
        import rasterio
        from matplotlib.colors import ListedColormap
        from rasterio.plot import show

        with rasterio.open(self.modelinput.riverrouting.file_path) as src:
            arr = src.read(1)
            nodata = src.nodata
            river_cells = arr > 0
            if nodata is not None:
                river_cells = river_cells & (arr != nodata)

            river_mask = np.ma.masked_where(
                ~river_cells,
                np.ones_like(arr, dtype=np.uint8),
            )
            show(
                river_mask,
                transform=src.transform,
                ax=ax,
                cmap=ListedColormap([river_color]),
                alpha=0.9,
            )

    def _default_vector_plot_kwargs(self, vector_obj):
        """Return default plot kwargs based on geometry type.

        Parameters
        ----------
        vector_obj : object
            Vector object with a ``geodata`` GeoDataFrame attribute.

        Returns
        -------
        dict
            Default plot keyword arguments (color, alpha, etc.).
        """
        gdf = getattr(vector_obj, "geodata", None)
        if gdf is None or gdf.empty:
            return {}

        geom_types = set(gdf.geometry.geom_type.dropna().unique().tolist())
        if geom_types & {"Point", "MultiPoint"}:
            return {
                "color": "#d73027",
                "markersize": 25,
                "alpha": 0.9,
            }
        if geom_types & {"LineString", "MultiLineString"}:
            return {
                "color": "#d73027",
                "linewidth": 1.4,
                "alpha": 0.9,
            }
        return {
            "color": "#d73027",
            "alpha": 0.55,
            "edgecolor": "white",
            "linewidth": 0.5,
        }

    def _vector_plot_kwargs(
        self,
        gdf,
        default_kwargs,
        column,
        cmap,
        legend,
        legend_kwds,
        kwargs,
    ):
        """Build validated keyword arguments for GeoDataFrame plotting.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            GeoDataFrame being plotted.
        default_kwargs : dict
            Default plot keyword arguments.
        column : str, optional
            Column name for value-based coloring.
        cmap : str, optional
            Colormap name.
        legend : bool, default False
            Whether to include a legend.
        legend_kwds : dict, optional
            Additional keyword arguments for the legend.
        kwargs : dict
            Additional user-provided keyword arguments.

        Returns
        -------
        dict
            Validated plot keyword arguments merged from all sources.
        """
        plot_kwargs = dict(default_kwargs)
        plot_kwargs.update(kwargs)

        if column is not None:
            if column not in gdf.columns:
                available_columns = ", ".join([str(col) for col in gdf.columns])
                msg = (
                    f"Column '{column}' not found in vector data. "
                    f"Available columns: {available_columns}."
                )
                raise ValueError(msg)
            plot_kwargs["column"] = column

        if cmap is not None:
            plot_kwargs["cmap"] = cmap

        if legend:
            plot_kwargs["legend"] = True
            auto_legend_kwds = {
                "shrink": 0.8,
                "aspect": 25,
                "pad": 0.02,
            }
            merged_legend_kwds = dict(auto_legend_kwds)
            if legend_kwds is not None:
                merged_legend_kwds.update(legend_kwds)
            if "column" in plot_kwargs and "label" not in merged_legend_kwds:
                merged_legend_kwds["label"] = str(plot_kwargs["column"])
            plot_kwargs["legend_kwds"] = merged_legend_kwds

        # GeoPandas cannot combine fixed color and value-based coloring.
        if "column" in plot_kwargs or "values" in plot_kwargs:
            plot_kwargs.pop("color", None)

        return plot_kwargs

    def _add_colorbar_axis(self, ax, plot_kwargs):
        """Attach a bounded colorbar axis when continuous legends are used.

        Parameters
        ----------
        ax : matplotlib.axes.Axes
            Axes to attach the colorbar to.
        plot_kwargs : dict
            Plot keyword arguments dict (modified in place to add ``cax``).
        """
        if not (
            plot_kwargs.get("legend", False)
            and "column" in plot_kwargs
            and "cax" not in plot_kwargs
        ):
            return

        from mpl_toolkits.axes_grid1 import make_axes_locatable

        divider = make_axes_locatable(ax)
        cax = divider.append_axes("right", size="4%", pad=0.08)
        plot_kwargs["cax"] = cax
        plot_kwargs["legend_kwds"].pop("shrink", None)

    def _resolve_label_column(self, gdf, show_labels, label_column):
        """Return effective label column and validate explicit label request.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            GeoDataFrame to inspect.
        show_labels : bool
            Whether labels are requested.
        label_column : str, optional
            Explicitly requested label column name.

        Returns
        -------
        str
            Effective label column name (``label_column`` if given, else
            ``"id"``).

        Raises
        ------
        ValueError
            If ``label_column`` is given but not found in ``gdf``.
        """
        effective_label_column = "id" if label_column is None else label_column
        if (
            show_labels
            and effective_label_column not in gdf.columns
            and label_column is not None
        ):
            available_columns = ", ".join([str(col) for col in gdf.columns])
            msg = (
                f"Label column '{label_column}' not found in vector data. "
                f"Available columns: {available_columns}."
            )
            raise ValueError(msg)
        return effective_label_column

    def _annotate_vector_labels(
        self,
        ax,
        gdf,
        show_labels,
        label_column,
        label_color,
        label_fontsize,
        label_weight,
    ):
        """Annotate feature labels on the map for supported geometries.

        Parameters
        ----------
        ax : matplotlib.axes.Axes
            Axes to annotate on.
        gdf : geopandas.GeoDataFrame
            GeoDataFrame with features to label.
        show_labels : bool
            Whether to display labels.
        label_column : str
            Column name containing label values.
        label_color : str, default "black"
            Color of label text.
        label_fontsize : int or float, default 8
            Font size for labels.
        label_weight : str, default "normal"
            Font weight for labels (``"normal"``, ``"bold"``, etc.).
        """
        if not (show_labels and label_column in gdf.columns):
            return

        for _, row in gdf.iterrows():
            geom = row.geometry
            if geom is None or geom.is_empty:
                continue
            point = geom if geom.geom_type == "Point" else geom.representative_point()
            ax.annotate(
                str(row[label_column]),
                (point.x, point.y),
                xytext=(3, 3),
                textcoords="offset points",
                fontsize=label_fontsize,
                color=label_color,
                weight=label_weight,
            )

    def _plot_attached_vector(
        self,
        vector_obj,
        default_kwargs,
        title=None,
        ax=None,
        show_mask=True,
        show_river=True,
        column=None,
        cmap=None,
        legend=False,
        legend_kwds=None,
        show_labels=True,
        label_column=None,
        label_color="black",
        label_fontsize=8,
        label_weight="normal",
        river_color="#1f78b4",
        **kwargs,
    ):
        """Plot an attached vector with context overlays and labels.

        Parameters
        ----------
        vector_obj : object
            Vector object with a ``geodata`` GeoDataFrame attribute.
        default_kwargs : dict
            Default plot keyword arguments by geometry type.
        title : str, optional
            Plot title. If ``None``, no title is drawn.
        ax : matplotlib.axes.Axes, optional
            Axes to plot on. If ``None``, a new figure/axes is created.
        show_mask : bool, default True
            Whether to overlay the catchment mask boundary.
        show_river : bool, default True
            Whether to overlay the river network.
        column : str, optional
            Column name for value-based coloring.
        cmap : str, optional
            Colormap for value-based coloring.
        legend : bool, default False
            Whether to display a legend.
        legend_kwds : dict, optional
            Legend keyword arguments.
        show_labels : bool, default True
            Whether to annotate feature labels.
        label_column : str, optional
            Column to use for labels (default ``"id"``).
        label_color : str, default "black"
            Color of label text.
        label_fontsize : int, default 8
            Font size for labels.
        label_weight : str, default "normal"
            Font weight for labels.
        river_color : str, default "#1f78b4"
            Color for the river overlay.
        **kwargs : dict
            Additional keyword arguments passed to ``GeoDataFrame.plot()``.

        Returns
        -------
        matplotlib.axes.Axes
            The axes object with the plot.
        """
        import matplotlib.pyplot as plt

        if ax is None:
            _, ax = plt.subplots(figsize=(8, 8))

        if show_mask:
            self.vct_mask.geodata.plot(
                ax=ax,
                facecolor="none",
                edgecolor="black",
                linewidth=1,
            )

        if show_river:
            self._add_river_overlay(ax, river_color=river_color)

        gdf = vector_obj.geodata
        if gdf is not None and not gdf.empty:
            plot_kwargs = self._vector_plot_kwargs(
                gdf,
                default_kwargs,
                column,
                cmap,
                legend,
                legend_kwds,
                kwargs,
            )
            self._add_colorbar_axis(ax, plot_kwargs)

            plot_kwargs["ax"] = ax
            gdf_plot = gdf
            if "column" in plot_kwargs:
                gdf_plot = _replace_infinite_values(gdf, plot_kwargs["column"])
                # Draw low values first and high values last (on top).
                gdf_plot = gdf_plot.sort_values(
                    by=plot_kwargs["column"],
                    ascending=True,
                    na_position="first",
                )

            gdf_plot.plot(**plot_kwargs)

            effective_label_column = self._resolve_label_column(
                gdf,
                show_labels,
                label_column,
            )
            self._annotate_vector_labels(
                ax,
                gdf,
                show_labels,
                effective_label_column,
                label_color,
                label_fontsize,
                label_weight,
            )

        ax.set_aspect("equal")
        if title is not None:
            ax.set_title(title)
        plt.tight_layout()
        return ax

    def _attach_vector_plot(self, vector_obj):
        """Attach a context-aware ``plot`` method to a vector object.

        The injected plotting helper overlays the catchment mask and river network,
        applies sensible defaults per geometry type, supports optional value-based
        coloring, and labels vector features.

        Line, point, and polygon geometries are rendered using GeoPandas plotting
        with the same options interface. The attached ``plot()`` takes an
        optional ``title``; without it, no title is drawn.

        Parameters
        ----------
        vector_obj : object
            Vector-like object that exposes a ``geodata`` GeoDataFrame.
        """
        if vector_obj is None:
            return

        default_kwargs = self._default_vector_plot_kwargs(vector_obj)

        def plot(ax=None, title=None, **kwargs):
            return self._plot_attached_vector(
                vector_obj,
                default_kwargs,
                title=title,
                ax=ax,
                **kwargs,
            )

        vector_obj.plot = plot

    def _infer_subcatchment_label_column(self, gdf, preferred=None):
        """Infer a label column for subcatchment polygons.

        Parameters
        ----------
        gdf : geopandas.GeoDataFrame
            GeoDataFrame to inspect.
        preferred : str, optional
            Preferred column name to check first.

        Returns
        -------
        str or None
            Name of the inferred label column, or ``None`` if not found.
        """
        if preferred is not None and preferred in gdf.columns:
            return preferred

        for candidate in [
            "id",
            "ID",
            "target_id",
            "VALUE",
            "buffer_id",
            "poi_id",
            "priority_id",
            "NR",
            "nr",
        ]:
            if candidate in gdf.columns:
                return candidate
        return None

    def _annotate_subcatchment_labels(
        self,
        ax,
        subcatchments_obj,
        label_column,
        label_color="black",
        label_fontsize=9,
        label_weight="bold",
    ):
        """Place labels in the middle of each subcatchment polygon.

        Parameters
        ----------
        ax : matplotlib.axes.Axes
            Axes to annotate on.
        subcatchments_obj : object
            Subcatchment vector object with a ``geodata`` GeoDataFrame.
        label_column : str
            Column name containing label values.
        label_color : str, default "black"
            Color of label text.
        label_fontsize : int, default 9
            Font size for labels.
        label_weight : str, default "bold"
            Font weight for labels.
        """
        if (
            label_column is None
            or label_column not in subcatchments_obj.geodata.columns
        ):
            return

        for _, row in subcatchments_obj.geodata.iterrows():
            point = row.geometry.representative_point()
            ax.annotate(
                str(row[label_column]),
                (point.x, point.y),
                xytext=(3, 3),
                textcoords="offset points",
                fontsize=label_fontsize,
                color=label_color,
                weight=label_weight,
            )

    def _plot_subcatchments_base(
        self,
        subcatchments_obj,
        ax=None,
        column="id",
        show_river=True,
        river_color="#1f78b4",
        alpha=0.6,
        edgecolor="white",
        linewidth=0.5,
        **kwargs,
    ):
        """Plot catchment boundary + subcatchments (+ optional river overlay).

        Parameters
        ----------
        subcatchments_obj : object
            Subcatchment vector object with a ``geodata`` GeoDataFrame.
        ax : matplotlib.axes.Axes, optional
            Axes to plot on. If ``None``, a new figure/axes is created.
        column : str, default "id"
            Column to use for feature coloring.
        show_river : bool, default True
            Whether to overlay the river network.
        river_color : str, default "#1f78b4"
            Color for the river overlay.
        alpha : float, default 0.6
            Transparency of subcatchment fill.
        edgecolor : str, default "white"
            Edge color of subcatchment polygons.
        linewidth : float, default 0.5
            Line width of subcatchment edges.
        **kwargs : dict
            Additional keyword arguments passed to ``GeoDataFrame.plot()``.

        Returns
        -------
        matplotlib.axes.Axes
            The axes object with the plot.
        """
        import matplotlib.pyplot as plt

        if ax is None:
            _, ax = plt.subplots(figsize=(8, 8))

        self.vct_mask.geodata.plot(
            ax=ax,
            facecolor="none",
            edgecolor="black",
            linewidth=1,
        )

        plot_kwargs = {
            "ax": ax,
            "alpha": alpha,
            "edgecolor": edgecolor,
            "linewidth": linewidth,
            "legend": False,
        }
        if column is not None and column in subcatchments_obj.geodata.columns:
            plot_kwargs["column"] = column
        plot_kwargs.update(kwargs)
        gdf_plot = subcatchments_obj.geodata
        if "column" in plot_kwargs:
            gdf_plot = _replace_infinite_values(gdf_plot, plot_kwargs["column"])
        gdf_plot.plot(**plot_kwargs)

        if show_river:
            self._add_river_overlay(ax, river_color=river_color)

        return ax

    def _plot_overlay_with_labels(
        self,
        ax,
        overlay_obj,
        show_overlay=True,
        show_labels=True,
        id_column=None,
        point_labels=False,
        label_color="black",
        label_fontsize=9,
        label_weight="bold",
        **plot_kwargs,
    ):
        """Plot an overlay vector and optionally annotate feature labels.

        Parameters
        ----------
        ax : matplotlib.axes.Axes
            Axes to plot on.
        overlay_obj : object
            Overlay vector object with a ``geodata`` GeoDataFrame.
        show_overlay : bool, default True
            Whether to display the overlay.
        show_labels : bool, default True
            Whether to annotate feature labels.
        id_column : str, optional
            Column name containing feature ids for labels.
        point_labels : bool, default False
            If ``True``, labels are placed at point coordinates; otherwise
            at the representative point of the geometry.
        label_color : str, default "black"
            Color of label text.
        label_fontsize : int, default 9
            Font size for labels.
        label_weight : str, default "bold"
            Font weight for labels.
        **plot_kwargs : dict
            Keyword arguments passed to ``GeoDataFrame.plot()``.
        """
        if not show_overlay:
            return

        overlay_obj.geodata.plot(ax=ax, **plot_kwargs)

        if not show_labels:
            return

        if id_column is None:
            return

        for _, row in overlay_obj.geodata.iterrows():
            if point_labels:
                x, y = row.geometry.x, row.geometry.y
                offset = (4, 4)
            else:
                point = row.geometry.representative_point()
                x, y = point.x, point.y
                offset = (3, 3)

            ax.annotate(
                str(row[id_column]),
                (x, y),
                xytext=offset,
                textcoords="offset points",
                fontsize=label_fontsize,
                color=label_color,
                weight=label_weight,
            )

    def _get_buffers_overlay_vector(self):
        """Return a polygon vector object for plotting buffers overlay."""
        if self._vct_buffers is None:
            msg = (
                "No buffers vector available. Call "
                "'vectorize_modelinput_buffers()' first."
            )
            raise ValueError(msg)
        return self.vct_buffers

    def _plot_coupled_subcatchments(
        self,
        subcatchments_obj,
        ax=None,
        column="id",
        show_river=True,
        show_labels=True,
        river_color="#1f78b4",
        alpha=0.6,
        edgecolor="white",
        linewidth=0.5,
        title=None,
        overlay_obj=None,
        overlay_kwargs=None,
        **kwargs,
    ):
        """Shared plot pipeline for coupled subcatchment vectors.

        Parameters
        ----------
        subcatchments_obj : object
            Subcatchment vector object with a ``geodata`` GeoDataFrame.
        ax : matplotlib.axes.Axes, optional
            Axes to plot on. If ``None``, a new figure/axes is created.
        column : str, default "id"
            Column to use for feature coloring.
        show_river : bool, default True
            Whether to overlay the river network.
        show_labels : bool, default True
            Whether to annotate subcatchment labels.
        river_color : str, default "#1f78b4"
            Color for the river overlay.
        alpha : float, default 0.6
            Transparency of subcatchment fill.
        edgecolor : str, default "white"
            Edge color of subcatchment polygons.
        linewidth : float, default 0.5
            Line width of subcatchment edges.
        title : str, optional
            Plot title. If ``None``, no title is drawn.
        overlay_obj : object, optional
            Optional overlay vector object to plot on top.
        overlay_kwargs : dict, optional
            Keyword arguments for overlay plotting.
        **kwargs : dict
            Additional keyword arguments passed to plotting functions.

        Returns
        -------
        matplotlib.axes.Axes
            The axes object with the plot.
        """
        import matplotlib.pyplot as plt

        ax = self._plot_subcatchments_base(
            subcatchments_obj,
            ax=ax,
            column=column,
            show_river=show_river,
            river_color=river_color,
            alpha=alpha,
            edgecolor=edgecolor,
            linewidth=linewidth,
            **kwargs,
        )

        if overlay_obj is not None:
            self._plot_overlay_with_labels(
                ax,
                overlay_obj,
                **(overlay_kwargs or {}),
            )

        if show_labels:
            label_column = self._infer_subcatchment_label_column(
                subcatchments_obj.geodata,
                preferred=column,
            )
            self._annotate_subcatchment_labels(
                ax,
                subcatchments_obj,
                label_column,
                label_color="black",
                label_fontsize=9,
                label_weight="bold",
            )

        ax.set_aspect("equal")
        if title is not None:
            ax.set_title(title)
        plt.tight_layout()
        return ax

    def _attach_buffer_subcatchments_plot(self, buffers_vector_obj):
        """Attach a convenience ``plot()`` to ``vct_buffers.vct_subcatchments``.

        Parameters
        ----------
        buffers_vector_obj : object
            Buffer vector object with a ``vct_subcatchments`` attribute.
        """
        subcatchments_obj = getattr(buffers_vector_obj, "vct_subcatchments", None)
        if subcatchments_obj is None:
            return

        def plot(
            ax=None,
            column="id",
            show_river=True,
            show_buffers=True,
            show_labels=True,
            fill_subcatchments=True,
            hide_largest=False,
            zoom_to_subcatchments=False,
            river_color="#1f78b4",
            buffer_edgecolor="#0b8043",
            buffer_linewidth=1.0,
            alpha=0.6,
            edgecolor="white",
            linewidth=0.5,
            title=None,
            **kwargs,
        ):
            from types import SimpleNamespace

            subcatchments_for_plot = subcatchments_obj
            if hide_largest and len(subcatchments_obj.geodata) > 1:
                gdf_plot = subcatchments_obj.geodata.copy()
                if "area" in gdf_plot.columns:
                    areas = gdf_plot["area"]
                else:
                    areas = gdf_plot.geometry.area
                gdf_plot = gdf_plot.loc[areas < areas.max()].copy()
                if not gdf_plot.empty:
                    subcatchments_for_plot = SimpleNamespace(geodata=gdf_plot)

            plot_column = column
            if not fill_subcatchments:
                plot_column = None
                kwargs.setdefault("facecolor", "none")
                kwargs.pop("cmap", None)
                kwargs.pop("categorical", None)
            elif (
                column is not None and column in subcatchments_for_plot.geodata.columns
            ):
                kwargs.setdefault("categorical", True)
                kwargs.setdefault("cmap", "tab20")

            overlay_obj = self._get_buffers_overlay_vector() if show_buffers else None
            overlay_kwargs = {
                "show_overlay": show_buffers,
                "show_labels": False,
                "id_column": None,
                "point_labels": False,
                "label_color": "black",
                "label_fontsize": 9,
                "label_weight": "bold",
                "facecolor": "none",
                "alpha": 1.0,
                "edgecolor": buffer_edgecolor,
                "linewidth": buffer_linewidth,
                "zorder": 3,
            }

            ax = self._plot_coupled_subcatchments(
                subcatchments_for_plot,
                ax=ax,
                column=plot_column,
                show_river=show_river,
                show_labels=show_labels,
                river_color=river_color,
                alpha=alpha,
                edgecolor=edgecolor,
                linewidth=linewidth,
                title=title,
                overlay_obj=overlay_obj,
                overlay_kwargs=overlay_kwargs,
                **kwargs,
            )

            if zoom_to_subcatchments and not subcatchments_for_plot.geodata.empty:
                xmin, ymin, xmax, ymax = subcatchments_for_plot.geodata.total_bounds
                width = xmax - xmin
                height = ymax - ymin
                margin_x = max(width * 0.2, float(self.rp.resolution) * 10.0)
                margin_y = max(height * 0.2, float(self.rp.resolution) * 10.0)
                ax.set_xlim(xmin - margin_x, xmax + margin_x)
                ax.set_ylim(ymin - margin_y, ymax + margin_y)

            return ax

        subcatchments_obj.plot = plot

    def _resolve_point_vector_target(self, target_input):
        """Resolve a target input to a point vector object and metadata.

        Parameters
        ----------
        target_input : str, pathlib.Path, or object
            Target input specification. Can be a ``vct_*`` property name,
            a file path, or a vector object with ``geodata`` and
            ``file_path`` attributes.

        Returns
        -------
        tuple
            ``(target_vector_obj, target_name, parent_property_name)``
            where ``parent_property_name`` is the ``vct_*`` property name
            if applicable, otherwise ``None``.

        Raises
        ------
        ValueError
            If the input is invalid or the vector contains no features.
        """
        parent_property_name = None
        if isinstance(target_input, str) and target_input.startswith("vct_"):
            if not hasattr(self, target_input):
                msg = f"Unknown vector property '{target_input}'."
                raise ValueError(msg)
            target_vector_obj = getattr(self, target_input)
            target_name = target_input
            parent_property_name = target_input
        elif hasattr(target_input, "geodata") and hasattr(target_input, "file_path"):
            target_vector_obj = target_input
            target_name = Path(target_vector_obj.file_path).stem
        else:
            target_vector_obj = self.vector_factory(
                Path(target_input),
                "Point",
                flag_clip=False,
            )
            self._ensure_vector_id_column(target_vector_obj)
            target_name = Path(target_input).stem

        gdf = target_vector_obj.geodata
        if gdf is None or gdf.empty:
            msg = "Point vector contains no features."
            raise ValueError(msg)

        if "geometry" not in gdf.columns:
            msg = "Point vector has no geometry column."
            raise ValueError(msg)

        geom_types = gdf.geometry.geom_type.dropna().unique().tolist()
        if any(gt not in ["Point", "MultiPoint"] for gt in geom_types):
            msg = "Target vector must contain only point geometries."
            raise ValueError(msg)

        return target_vector_obj, target_name, parent_property_name

    def _attach_subcatchments_plot(self, points_vector_obj):
        """Attach a convenience ``plot()`` to the coupled subcatchments vector.

        Parameters
        ----------
        points_vector_obj : object
            Point vector object with a ``vct_subcatchments`` attribute.
        """
        subcatchments_obj = getattr(points_vector_obj, "vct_subcatchments", None)
        if subcatchments_obj is None:
            return

        def plot(
            ax=None,
            column="id",
            show_river=True,
            show_labels=True,
            river_color="#1f78b4",
            poi_color="red",
            poi_markersize=35,
            alpha=0.6,
            edgecolor="white",
            linewidth=0.5,
            title=None,
            **kwargs,
        ):
            overlay_kwargs = {
                "show_overlay": True,
                "show_labels": False,
                "id_column": None,
                "point_labels": True,
                "label_color": "black",
                "label_fontsize": 9,
                "label_weight": "bold",
                "color": poi_color,
                "markersize": poi_markersize,
                "zorder": 3,
            }

            return self._plot_coupled_subcatchments(
                subcatchments_obj,
                ax=ax,
                column=column,
                show_river=show_river,
                show_labels=show_labels,
                river_color=river_color,
                alpha=alpha,
                edgecolor=edgecolor,
                linewidth=linewidth,
                title=title,
                overlay_obj=points_vector_obj,
                overlay_kwargs=overlay_kwargs,
                **kwargs,
            )

        subcatchments_obj.plot = plot

    def _unlink_vector_dataset(self, vector_path):
        """Remove an existing vector dataset before re-writing it.

        Parameters
        ----------
        vector_path : str or pathlib.Path
            Path to the vector file (shapefile or other format).
        """
        vector_path = Path(vector_path)
        if vector_path.suffix.lower() == ".shp":
            for suffix in [".shp", ".shx", ".dbf", ".prj", ".cpg", ".qix", ".mshp"]:
                part = vector_path.with_suffix(suffix)
                if part.exists():
                    part.unlink()
        elif vector_path.exists():
            vector_path.unlink()

    def _delineate_target_ids(self, arr_target_ids, routing_table, individually=True):
        """Delineate the subcatchments draining to target pixels.

        The subcatchments are delineated with SAGA-GIS (see
        :func:`pywatemsedem.io.modeloutput.define_subcatchments_saga`) on the
        given routing table. Subcatchments delineated individually are cached
        per routing table (and its modification time) and target pixels, so
        delineating the same target again (e.g. the priority points, see
        :meth:`identify_priority_areas`) does not run SAGA-GIS again.

        Parameters
        ----------
        arr_target_ids: numpy.ndarray
            Target id per pixel of the model grid. Only pixels with a positive
            id are targets, a target can consist of multiple pixels.
        routing_table: pathlib.Path
            Routing table to delineate with (e.g. ``routing_non_river``).
        individually: bool, default True
            If True, the subcatchment of every target is delineated separately,
            i.e. the full upstream area of the target, independent of the
            other targets. Subcatchments can be nested. If False, all
            subcatchments are delineated at once and every pixel belongs to
            the first target it drains to, i.e. the direct drainage area of
            the target. Subcatchments do not overlap.

        Returns
        -------
        gdf_subcatchments: geopandas.GeoDataFrame
            One (multi)polygon per target with an ``id`` column (target id).
        masks: dict
            Boolean array per target id, True for the pixels of the
            subcatchment of the target.
        """
        nodata = self.rp.nodata
        arr_target_ids = np.asarray(arr_target_ids, dtype=np.float64)
        valid = np.isfinite(arr_target_ids) & (arr_target_ids > 0)
        if not pd.isna(nodata):
            valid &= arr_target_ids != nodata
        target_ids = np.unique(arr_target_ids[valid]).astype(np.int64)
        if target_ids.size == 0:
            msg = "No targets (positive ids) found to delineate subcatchments for."
            raise ValueError(msg)

        routing_table = Path(routing_table)
        routing_key = (str(routing_table.resolve()), routing_table.stat().st_mtime_ns)
        # geometry and flat pixel indices of the subcatchment per target id
        subcatchments = {}
        groups = []
        for i in target_ids if individually else []:
            key = (*routing_key, *np.flatnonzero(valid & (arr_target_ids == i)))
            if key in self._subcatchment_cache:
                subcatchments[int(i)] = self._subcatchment_cache[key]
            else:
                groups.append(([i], key))
        if not individually:
            groups.append((target_ids, None))

        with tempfile.TemporaryDirectory(dir=self.postprocessing_folder) as workdir:
            workdir = Path(workdir)
            for ids, key in groups:
                tag = str(ids[0]) if individually else "all"
                arr_targets = np.where(
                    valid & np.isin(arr_target_ids, ids), arr_target_ids, nodata
                ).astype(np.float32)
                rst_targets = workdir / f"targets_{tag}.rst"
                write_arr_as_rst(
                    arr_targets, rst_targets, np.float32, self.rp.rasterio_profile
                )
                rst_subcatchments, vct_subcatchments = define_subcatchments_saga(
                    rst_targets, routing_table, workdir, self.rp.gdal_profile, tag=tag
                )
                gdf = gpd.read_file(vct_subcatchments)
                arr_subcatchments, _ = load_raster(rst_subcatchments)
                for i in ids:
                    # one target can produce multiple polygon parts
                    subcatchments[int(i)] = (
                        gdf.loc[gdf["VALUE"] == i].union_all(),
                        np.flatnonzero(arr_subcatchments == i),
                    )
                if key is not None:
                    self._subcatchment_cache[key] = subcatchments[int(ids[0])]

        ids = sorted(subcatchments)
        gdf_subcatchments = gpd.GeoDataFrame(
            {"id": np.array(ids, dtype=np.int64)},
            geometry=[subcatchments[i][0] for i in ids],
            crs=self.rp.gdal_profile["epsg"],
        )
        masks = {}
        for i in ids:
            mask = np.zeros(arr_target_ids.shape, dtype=bool)
            mask.flat[subcatchments[i][1]] = True
            masks[i] = mask
        return gdf_subcatchments, masks

    def identify_subcatchments(
        self,
        target_input,
        individually=True,
        id_column=None,
        routing_table=None,
    ):
        """Identify the subcatchments draining to points.

        Parameters
        ----------
        target_input: str, pathlib.Path or vector object
            Point vector input. Preferred usage is a ``vct_*`` property name,
            for example ``"vct_poi"`` or ``"vct_priority_points"``. For
            ``"vct_buffers"``, the points are the buffer outlet pixels of
            ``self.modelinput.buffers``.
        individually: bool, default True
            If True, the subcatchment of every point is its full upstream area,
            independent of the other points, so subcatchments can be nested
            (e.g. POI). If False, the subcatchment of every point is its direct
            drainage area, i.e. every pixel belongs to the first point it
            drains to, so subcatchments do not overlap (e.g. buffers). See
            :meth:`_delineate_target_ids`.
        id_column: str, optional
            Field name in point vector used as subcatchment id. Not used for
            ``"vct_buffers"``, where the buffer id is the subcatchment id.
        routing_table: str or pathlib.Path, optional
            Routing table to delineate with. If ``None``, uses
            ``routing_non_river``.

        Returns
        -------
        pathlib.Path
            Path to ``vct_subcatchments``, named
            ``<vector stem>_subcatchments.shp``, also attached to the vector
            object as ``vct_subcatchments``.

        Notes
        -----
        Every subcatchment holds its sediment balance (see
        :meth:`calculate_sediment_balance`), computed on the pixels of the
        subcatchment:

        - *id* (int): point id
        - *area* (float): area of the subcatchment (m²)
        - *npixels* (int): number of pixels of the subcatchment
        - *sedi_in* (float): sediment flowing into the subcatchment from
          pixels outside it (kg), e.g. pixels routing part of their sediment
          to a second target in the subcatchment
        - *sedi_out* (float): sediment flowing out of the subcatchment (kg),
          i.e. the sediment delivered to the point
        - *sdout_ha* (float): ``sedi_out`` per hectare subcatchment (ton/ha)
        - *sedi_exp* (float): sediment exported to the river in the
          subcatchment (kg)
        - *sewer_in* (float): sediment entering the sewer in the subcatchment
          (kg)
        - *erosion*, *deposition* (float): netto erosion and deposition of the
          subcatchment (kg)
        - *gross_eros*, *gross_depo* (float): sum of the erosion and deposition
          of all pixels in the subcatchment (kg)

        The estimated sediment trapping efficiency is not included, as it is
        not meaningful for a subcatchment. With ``individually=False``, the
        subcatchment of a point only holds its direct drainage area, so
        ``sedi_in`` includes the sediment flowing in from the subcatchments of
        the upstream points.
        """
        if routing_table is None:
            routing_table = self.routing_non_river.file_path
            if not routing_table.exists():
                self.remove_river_routing()

        if target_input == "vct_buffers":
            vector_obj = self.vct_buffers
            # WaTEM/SEDEM buffer maps encode the buffer body as id + 2^14 and
            # the outlet pixels as id, only the outlets are targets.
            arr_buffers = self.modelinput.buffers.arr.astype(np.int64)
            arr_target_ids = np.where(
                (arr_buffers > 0) & (arr_buffers <= 2**14), arr_buffers, 0
            )
        else:
            vector_obj, _, _ = self._resolve_point_vector_target(target_input)
            id_column = self._infer_point_id_column(vector_obj.geodata, id_column)
            arr_target_ids = vector_obj.rasterize(
                self.modelinput.compositelanduse.file_path,
                self.epsg,
                col=id_column,
                dtype_raster="integer",
                nodata=self.rp.nodata,
                gdal=False,
            )
            point_ids = vector_obj.geodata[id_column].astype(np.int64)
            missing = set(point_ids) - set(np.unique(arr_target_ids).astype(np.int64))
            if missing:
                msg = (
                    f"Points with id {sorted(missing)} are outside the model domain "
                    "or share a model pixel with another point, no subcatchment "
                    "can be delineated for them."
                )
                raise ValueError(msg)

        gdf_subcatchments, masks = self._delineate_target_ids(
            arr_target_ids, Path(routing_table), individually=individually
        )
        gdf_subcatchments = gdf_subcatchments.merge(
            self._subcatchment_sediment_balance(masks, individually),
            on="id",
            how="left",
        )

        vct_subcatchments = (
            self.postprocessing_folder
            / f"{Path(vector_obj.file_path).stem}_subcatchments.shp"
        )
        self._unlink_vector_dataset(vct_subcatchments)
        gdf_subcatchments.to_file(vct_subcatchments, spatial_index="YES")
        vector_obj.vct_subcatchments = self.vector_factory(
            vct_subcatchments, "Polygon", flag_clip=False
        )
        if target_input == "vct_buffers":
            self._attach_buffer_subcatchments_plot(vector_obj)
        else:
            self._attach_subcatchments_plot(vector_obj)

        return vct_subcatchments

    def _subcatchment_sediment_balance(self, masks, individually):
        """Compute the sediment balance per subcatchment.

        See :meth:`identify_subcatchments` for the columns.

        Parameters
        ----------
        masks: dict
            Boolean array per subcatchment id, see
            :meth:`_delineate_target_ids`.
        individually: bool
            If True, subcatchments can be nested, so the balance is computed
            per subcatchment. If False, subcatchments do not overlap, so the
            balance is computed for all subcatchments at once.

        Returns
        -------
        df_balance: pandas.DataFrame
            One row per subcatchment.
        """
        shape = next(iter(masks.values())).shape
        if individually:
            groups = [{i: mask} for i, mask in masks.items()]
        else:
            groups = [masks]
        lst_df = []
        for group in groups:
            arr_ids = np.zeros(shape, dtype=np.int64)
            for i, mask in group.items():
                arr_ids[mask] = i
            lst_df.append(self._sediment_balance(arr_ids, arr_ids > 0))
        df_balance = pd.concat(lst_df, ignore_index=True)
        df_balance["sdout_ha"] = (df_balance["sedi_out"] / 1000) / (
            df_balance["area"] / 10000
        )
        return df_balance[
            [
                "id",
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
        ]

    def _select_priority_subcatchment_raster(self, source):
        """Return raster array used to identify priority subcatchments.

        Parameters
        ----------
        source: str
            One of "sedi_out", "sedi_export" or "sedi_export + sewer_in".

        Returns
        -------
        numpy.ndarray
            Raster array with nodata defined by the active raster profile.
        """
        source_key = source.replace(" ", "").lower()

        if source_key in ["sedi_out", "sediout"]:
            return self.modeloutput.sedi_out.arr.copy()

        if source_key in ["sedi_export", "sediexport"]:
            return self.modeloutput.sedi_export.arr.copy()

        if source_key in ["sedi_export+sewer_in", "sediexport+sewerin"]:
            nodata = self.rp.nodata

            try:
                arr_sedi_export = self.modeloutput.sedi_export.arr.astype(np.float64)
                arr_sewer_in = self.modeloutput.sewer_in.arr.astype(np.float64)
            except AttributeError as exc:
                msg = (
                    "Cannot use 'sedi_export + sewer_in': required model output "
                    "rasters are missing."
                )
                raise ValueError(msg) from exc

            if pd.isna(nodata):
                valid_sedi_export = ~np.isnan(arr_sedi_export)
                valid_sewer_in = ~np.isnan(arr_sewer_in)
            else:
                valid_sedi_export = arr_sedi_export != nodata
                valid_sewer_in = arr_sewer_in != nodata

            arr_priority = np.where(valid_sedi_export, arr_sedi_export, 0.0)
            arr_priority += np.where(valid_sewer_in, arr_sewer_in, 0.0)

            valid_any = valid_sedi_export | valid_sewer_in
            arr_priority = np.where(valid_any, arr_priority, nodata)

            return arr_priority

        msg = (
            "Unknown source for priority subcatchments. "
            "Use one of: 'sedi_out', 'sedi_export', 'sedi_export + sewer_in'."
        )
        raise ValueError(msg)

    def _resolve_priority_area_params(self, source, approach, nmax, threshold):
        """Validate arguments and resolve derived parameters.

        Parameters
        ----------
        source, approach, nmax, threshold
            See :meth:`identify_priority_areas`.

        Returns
        -------
        tuple
            ``(source_key, approach_key, arr_priority, max_subcatchments,
            threshold_percentage)``.
        """

        source_key = source.replace(" ", "").lower()
        approach_key = approach.replace(" ", "").lower()
        if approach_key not in ["n", "percentage"]:
            msg = "Unknown approach. Use one of: 'n', 'percentage'."
            raise ValueError(msg)
        if source_key in ["sedi_out", "sediout"] and approach_key != "n":
            msg = "source='sedi_out' only supports approach='n'."
            raise ValueError(msg)

        arr_priority = self._select_priority_subcatchment_raster(source)
        nodata = self.rp.nodata
        valid_mask = (
            ~np.isnan(arr_priority) if pd.isna(nodata) else arr_priority != nodata
        )
        if not np.any(valid_mask):
            msg = "No valid source values found for identifying priority subcatchments."
            raise ValueError(msg)

        if approach_key == "n":
            if nmax is None or int(nmax) <= 0:
                msg = "For approach 'n', 'nmax' must be a positive integer."
                raise ValueError(msg)
            max_subcatchments = int(nmax)
            threshold_percentage = None
        else:
            max_subcatchments = None
            threshold_percentage = float(threshold)
            if threshold_percentage <= 0 or threshold_percentage > 100:
                msg = "For approach 'percentage', 'threshold' must be in (0, 100]."
                raise ValueError(msg)

        return (
            source_key,
            approach_key,
            arr_priority,
            max_subcatchments,
            threshold_percentage,
        )

    def identify_priority_areas(
        self,
        source="sedi_out",
        approach="n",
        nmax=10,
        threshold=50,
    ):
        """Identify priority areas

        Parameters
        ----------
        source: str, default "sedi_out"
            Raster source used to rank priority subcatchments. Supported values:
            "sedi_out", "sedi_export", "sedi_export + sewer_in". ``source="sedi_out"``
            only supports ``approach="n"`` (see ``approach``).
        approach: str, default "n"
            Selection approach for priority subcatchments.

            - "n": select top ``nmax`` subcatchments.
            - "percentage": select subcatchments until cumulative selected load
              exceeds ``threshold`` (%). Not available for ``source="sedi_out"``.
        nmax: int, default 10
            Maximum number of priority subcatchments for approach "n".
        threshold: float, default 50
            Target cumulative percentage (0-100] of total source raster load
            for approach "percentage".

        Note
        ----
        Algorithm to identify priority areas:

        1. Load source raster as an array.
        2. Identify the pixel with the highest remaining source value.
        3. Identify the subcatchment draining to that pixel.
        4. Set all source values within that subcatchment to no_value, so it
           cannot be picked again.
        5. Repeat 2-4 until ``approach`` says to stop:

           - "n": stop after ``nmax`` subcatchments.
           - "percentage": stop once cumulative selected load exceeds
             ``threshold`` (%).

        Subcatchments are delineated on ``routing_non_river`` (always
        excludes river-sourced routing), or on ``routing_non_sinks`` (also
        excludes sewer-sourced routing) when ``sewer_in`` is part of
        ``source``. Since routing is single-direction (never dichotomous
        for this delineation), two subcatchments can then only ever be
        disjoint or nested, never partially overlapping.
        For ``source="sedi_export"``/``"sedi_export + sewer_in"`` this means
        priority subcatchments can never nest at all, so
        ``approach="percentage"`` (only usable with those sources) never
        needs to check for it.

        For ``source="sedi_out"`` (``approach="n"`` only), nesting can still
        happen -- and not just from pixels tying on the exact same value:
        since each priority's subcatchment is delineated as its own full
        upstream contributing area, independent of what other rounds
        already claimed, a *later*-found (lower-value) priority can turn
        out to be hydrologically downstream of an *earlier*-found one,
        making its subcatchment the parent of that earlier one's.
        Whenever one priority's subcatchment (nearly) fully contains
        another's, only the parent (outermost) subcatchment is kept, and
        it is re-attributed to whichever point -- its own, or one of the
        ones absorbed into it -- has the highest ranking value (ties
        broken by the most downstream point); that value is also what the
        final outputs are sorted on. See
        :meth:`_drop_nested_priority_duplicates`. Dropping nested
        duplicates can leave fewer than ``nmax`` priorities, so steps 2-4
        are repeated with a higher round count until exactly ``nmax``
        non-nested priorities are found or no more valid source cells
        remain.

        Outputs
        -------
        - Priority points-of-interest (POI) in
          ``<postprocessing>/priority_points.shp``, exposed via
          ``self.vct_priority_points``.
        - Coupled priority subcatchments in
          ``<postprocessing>/priority_points_subcatchments.shp``, exposed via
          ``self.vct_priority_points.vct_subcatchments``.

        Both outputs carry the raster value that made each priority a
        priority (highest remaining source value at the time it was picked)
        in a ``source_val`` column, and are sorted from highest to lowest
        ``source_val``.
        """
        (
            source_key,
            approach_key,
            arr_priority,
            max_subcatchments,
            threshold_percentage,
        ) = self._resolve_priority_area_params(source, approach, nmax, threshold)

        include_sewer_in_source = source_key in [
            "sedi_export+sewer_in",
            "sediexport+sewerin",
        ]
        priority_routing_table = (
            self.routing_non_sinks.file_path
            if include_sewer_in_source
            else self.routing_non_river.file_path
        )

        tempfolder = self._workflow_subdir("priority")
        valid = _priority_valid_mask(arr_priority, self.rp.nodata)
        selection = {
            "arr": arr_priority.copy(),
            "total": arr_priority[valid].sum(),
            "cumulative": 0.0,
            "rounds": 0,
            "exhausted": False,
            "points": [],
        }

        # Approach "percentage" is only ever used with sources that are
        # guaranteed nesting-free (see docstring), so it skips the nesting
        # check and the retry-until-nmax loop entirely.
        nrounds = max_subcatchments
        while True:
            self._select_priority_points(
                selection, priority_routing_table, nrounds, threshold_percentage
            )
            self._write_priority_points(
                selection, tempfolder, cumperc=approach_key == "percentage"
            )
            # the subcatchments are already delineated (and cached) while
            # selecting the points
            self.identify_subcatchments(
                "vct_priority_points",
                individually=True,
                id_column="id",
                routing_table=priority_routing_table,
            )

            if approach_key != "n":
                break

            self._drop_nested_priority_duplicates("source_val")
            survivor_count = len(self.vct_priority_points.geodata)
            if survivor_count >= max_subcatchments or selection["exhausted"]:
                # Either we have enough, or the search already exhausted all
                # valid source cells and asking for more won't help.
                break
            # the selection rounds are deterministic, so continue the
            # selection with extra rounds instead of starting over
            nrounds = selection["rounds"] + max_subcatchments - survivor_count

        if approach_key == "n":
            # A round can still overshoot with several non-nested ties (e.g.
            # parallel tributaries); keep only the top `nmax`.
            self._trim_priority_points_to_nmax("source_val", max_subcatchments)

        self._finalize_priority_outputs()

        # `tempfolder` only ever holds intermediate files: everything
        # meaningful has just been copied out to the main postprocessing
        # folder by `_finalize_priority_outputs`.
        shutil.rmtree(tempfolder, ignore_errors=True)

    def _select_priority_points(
        self, selection, routing_table, nrounds=None, threshold_percentage=None
    ):
        """Select priority points in rounds until a stopping criterion is reached.

        Every round, the pixels with the highest remaining source value become
        priority points (one point per pixel if several pixels tie), the
        subcatchment of every point is delineated (see
        :meth:`_delineate_target_ids`) and the source values within these
        subcatchments are set to nodata, so they cannot be picked again. The
        selection is updated in place, so it can be continued with a higher
        ``nrounds``.

        Parameters
        ----------
        selection: dict
            Selection state, see :meth:`identify_priority_areas`.
        routing_table: pathlib.Path
            Routing table to delineate the subcatchments with.
        nrounds: int, optional
            Stop once ``nrounds`` rounds are done in total.
        threshold_percentage: float, optional
            Stop once the cumulative selected source load exceeds this
            percentage of the total source load.
        """
        nodata = self.rp.nodata
        arr = selection["arr"]
        while True:
            if nrounds is not None and selection["rounds"] >= nrounds:
                return
            if threshold_percentage is not None and selection["points"]:
                if selection["points"][-1]["cumperc"] >= threshold_percentage:
                    return
            valid = _priority_valid_mask(arr, nodata)
            if not np.any(valid):
                selection["exhausted"] = True
                return

            source_value = arr[valid].max()
            rows, cols = np.where(valid & (arr == source_value))
            first_id = len(selection["points"]) + 1
            arr_target_ids = np.zeros(arr.shape, dtype=np.int64)
            arr_target_ids[rows, cols] = np.arange(first_id, first_id + rows.size)
            _, masks = self._delineate_target_ids(
                arr_target_ids, routing_table, individually=True
            )

            # selected load of the round, overlap-safe on the raster cells
            mask_round = np.logical_or.reduce(list(masks.values()))
            selection["cumulative"] += arr[mask_round & valid].sum()
            total = selection["total"]
            cumperc = 100 * selection["cumulative"] / total if total != 0 else np.nan
            arr[mask_round] = nodata

            points = RasterMemory(arr_target_ids, self.rp).to_points(column="id")
            points["source_val"] = source_value
            points["cumperc"] = cumperc
            columns = ["id", "source_val", "row", "col", "cumperc", "geometry"]
            selection["points"].extend(points[columns].to_dict("records"))
            selection["rounds"] += 1

    def _write_priority_points(self, selection, folder, cumperc=False):
        """Write the selected priority points and set them as ``vct_priority_points``.

        Parameters
        ----------
        selection: dict
            Selection state, see :meth:`_select_priority_points`.
        folder: pathlib.Path
            Folder to write the points to.
        cumperc: bool, default False
            Keep the cumulative selected source load (%) as ``cumperc``.
        """
        gdf_points = gpd.GeoDataFrame(
            selection["points"], geometry="geometry", crs=self.epsg
        )
        if not cumperc:
            gdf_points = gdf_points.drop(columns="cumperc")

        vct_points = folder / "priority_points.shp"
        self._unlink_vector_dataset(vct_points)
        gdf_points.to_file(vct_points, spatial_index="YES")
        self.vct_priority_points = vct_points

    def _drop_nested_priority_duplicates(self, value_column):
        """Drop priorities whose subcatchment is nested inside another's.

        A priority's subcatchment can end up fully (or nearly) contained
        within another priority's subcatchment. This is not limited to
        pixels that tie on the exact same raster value: each priority's
        subcatchment is delineated as its own, full upstream contributing
        area, independent of what earlier or later search rounds already
        claimed -- so a *later*-found (and therefore lower-value) priority
        can perfectly well turn out to be hydrologically downstream of an
        *earlier*-found one, making its subcatchment the parent of that
        earlier one's.

        For every family of nested subcatchments, only the outermost
        (parent) one is kept; the rest are dropped. The kept subcatchment
        is not attributed to whichever point it was originally found for:
        it is re-attributed to whichever point -- its own, or one of the
        ones absorbed into it -- has the highest ranking value, since that
        is what actually justifies the priority (and is also the value the
        final outputs are sorted on). Ties on that value are broken by
        picking the most downstream of the tied points (largest own
        subcatchment). Remaining points/subcatchments are renumbered 1..M
        in decreasing priority order.

        Parameters
        ----------
        value_column : str
            Name of the column on ``self.vct_priority_points.geodata``
            holding the raster value used to rank priorities.
        """
        points_obj = self.vct_priority_points
        subcatchments_obj = getattr(points_obj, "vct_subcatchments", None)
        if subcatchments_obj is None:
            return

        original_gdf_points = points_obj.geodata
        gdf_sub = subcatchments_obj.geodata
        if "id" not in gdf_sub.columns:
            return

        geom_by_id = gdf_sub.set_index("id").geometry
        if len(geom_by_id) < 2:
            return

        # Largest subcatchment first: the most-downstream candidate.
        ids_sorted = sorted(
            geom_by_id.index, key=lambda i: geom_by_id[i].area, reverse=True
        )

        drop_ids = set()
        parent_of = {}
        kept = []
        for cand_id in ids_sorted:
            cand_geom = geom_by_id[cand_id]
            container_id = next(
                (
                    keep_id
                    for keep_id in kept
                    if cand_geom.intersection(geom_by_id[keep_id]).area
                    >= 0.98 * cand_geom.area
                ),
                None,
            )
            if container_id is not None:
                drop_ids.add(cand_id)
                parent_of[cand_id] = container_id
            else:
                kept.append(cand_id)

        if not drop_ids:
            return

        # Re-attribute each surviving subcatchment to the highest-value
        # point among itself and everything absorbed into it (ties broken
        # by the most downstream, i.e. largest own subcatchment).
        points_by_id = original_gdf_points.set_index("id", drop=False)
        family = {keep_id: [keep_id] for keep_id in kept}
        for dropped_id, keep_id in parent_of.items():
            family[keep_id].append(dropped_id)

        gdf_points = original_gdf_points[
            original_gdf_points["id"].isin(kept)
        ].set_index("id", drop=False)
        for keep_id, member_ids in family.items():
            member_values = points_by_id.loc[member_ids, value_column].astype(float)
            tied_ids = member_values.index[member_values == member_values.max()]
            best_id = max(tied_ids, key=lambda i: geom_by_id[i].area)
            best_row = points_by_id.loc[best_id]
            for col in gdf_points.columns:
                if col != "id":
                    gdf_points.loc[keep_id, col] = best_row[col]

        gdf_points = gdf_points.sort_values(value_column, ascending=False).reset_index(
            drop=True
        )
        self._sync_priority_subcatchments_and_renumber(gdf_points)

    def _sync_priority_subcatchments_and_renumber(self, gdf_points):
        """Persist a filtered/re-sorted priority-points selection.

        Filters ``self.vct_priority_points.vct_subcatchments`` down to the
        ids present in ``gdf_points``, renumbers both 1..N following
        ``gdf_points``'s current row order, and writes the result back
        in-memory.

        Parameters
        ----------
        gdf_points : geopandas.GeoDataFrame
            Final priority points, already filtered and sorted by priority
            (highest first). Must still use the pre-renumbering ``id``
            values.
        """
        points_obj = self.vct_priority_points
        subcatchments_obj = getattr(points_obj, "vct_subcatchments", None)

        id_remap = {old: new for new, old in enumerate(gdf_points["id"], start=1)}
        gdf_points = gdf_points.copy()
        gdf_points["id"] = gdf_points["id"].map(id_remap)
        points_obj.geodata = gdf_points

        if subcatchments_obj is not None:
            gdf_sub = subcatchments_obj.geodata
            gdf_sub = gdf_sub[gdf_sub["id"].isin(id_remap)].reset_index(drop=True)
            gdf_sub["id"] = gdf_sub["id"].map(id_remap)
            subcatchments_obj.geodata = gdf_sub

    def _trim_priority_points_to_nmax(self, value_column, nmax):
        """Keep only the top ``nmax`` priorities by selection value.

        Used for approach "n": after dropping nested duplicates, the search
        can still have found more independent (non-nested) priorities than
        requested, e.g. several tied but non-nested pixels found in the
        same round (parallel tributaries). Only the highest-ranked ``nmax``
        are kept; the rest are dropped and the survivors are renumbered
        1..nmax in decreasing priority order.

        Parameters
        ----------
        value_column : str
            Name of the column on ``self.vct_priority_points.geodata``
            holding the raster value used to rank priorities.
        nmax : int
            Maximum number of priorities to keep.
        """
        gdf_points = self.vct_priority_points.geodata
        if len(gdf_points) <= nmax:
            return

        gdf_points = gdf_points.sort_values(value_column, ascending=False).head(nmax)
        self._sync_priority_subcatchments_and_renumber(gdf_points)

    def _finalize_priority_outputs(self):
        """Sort priority points/subcatchments by selection value and persist.

        Every priority point carries the raster value that made it a priority
        as ``source_val`` (and for approach "percentage" the cumulative
        selected source load as ``cumperc``). These columns are copied onto
        each priority's matching subcatchment (joined on the shared ``id``
        column), so both outputs expose the same values. Both are then sorted
        from highest to lowest ``source_val`` and written to their final,
        canonical shapefile names, replacing the intermediate working files.
        """
        points_obj = self.vct_priority_points
        subcatchments_obj = points_obj.vct_subcatchments

        gdf_points = points_obj.geodata.sort_values(
            "source_val", ascending=False
        ).reset_index(drop=True)
        old_points_path = Path(points_obj.file_path)

        gdf_sub = subcatchments_obj.geodata.copy()
        for column in ["source_val", "cumperc"]:
            if column in gdf_points.columns:
                gdf_sub[column] = gdf_sub["id"].map(gdf_points.set_index("id")[column])
        gdf_sub = gdf_sub.sort_values("source_val", ascending=False).reset_index(
            drop=True
        )
        old_subcatchments_path = Path(subcatchments_obj.file_path)

        points_path = self.postprocessing_folder / "priority_points.shp"
        self._unlink_vector_dataset(old_points_path)
        gdf_points.to_file(points_path, spatial_index="YES")
        self.vct_priority_points = points_path

        subcatchments_path = (
            self.postprocessing_folder / "priority_points_subcatchments.shp"
        )
        self._unlink_vector_dataset(old_subcatchments_path)
        gdf_sub.to_file(subcatchments_path, spatial_index="YES")
        self.vct_priority_subcatchments = subcatchments_path

    def convert_output_rsts_to_ton(self):
        """Convert kg-unit modeloutput rasters to ton and expose them on ``self``.

        Converts ``sedi_out``, ``sedi_in``, ``watereros_kg`` and ``sedi_export``
        from kg to ton (divide by 1000). Output rasters are written to
        ``self.postprocessing_folder`` and each is exposed as a raster-factory
        wrapped attribute:

        - ``self.sedi_out_ton``
        - ``self.sedi_in_ton``
        - ``self.watereros_ton``
        - ``self.sedi_export_ton``

        If a source filename contains ``_kg`` it is replaced with ``_ton``;
        otherwise ``_ton`` is appended to the stem.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path

        sources = {
            "sedi_out_ton": self.modeloutput.sedi_out,
            "sedi_in_ton": self.modeloutput.sedi_in,
            "watereros_ton": self.modeloutput.watereros_kg,
            "sedi_export_ton": self.modeloutput.sedi_export,
        }
        nodata = self.rp.nodata
        for attr_name, src in sources.items():
            src_path = Path(src.file_path)
            if not src_path.exists():
                logger.warning("Skipping missing raster: %s", src_path)
                continue

            arr_ton = np.where(src.arr == nodata, src.arr, src.arr / 1000.0)

            if "_kg" in src_path.stem:
                out_name = src_path.name.replace("_kg", "_ton")
            else:
                out_name = f"{src_path.stem}_ton{src_path.suffix}"
            rst_out = self.postprocessing_folder / out_name

            write_arr_as_rst(arr_ton, rst_out, "float32", self.rp.rasterio_profile)
            setattr(self, attr_name, self.raster_factory(rst_out, flag_mask=False))

    @property
    def erosion(self):
        """Return the erosion raster.

        If the raster does not exist yet, it is created via
        :meth:`split_watereros`.
        """
        if self._erosion is None:
            self.split_watereros()
        return self._erosion

    @erosion.setter
    def erosion(self, raster):
        """Set the erosion raster.

        Parameters
        ----------
        raster: pathlib.Path or str
            Path to an existing erosion raster.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path
        self._erosion = self.raster_factory(raster, flag_mask=False)

    @property
    def deposition(self):
        """Return the deposition raster.

        If the raster does not exist yet, it is created via
        :meth:`split_watereros`.
        """
        if self._deposition is None:
            self.split_watereros()
        return self._deposition

    @deposition.setter
    def deposition(self, raster):
        """Set the deposition raster.

        Parameters
        ----------
        raster: pathlib.Path or str
            Path to an existing deposition raster.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path
        self._deposition = self.raster_factory(raster, flag_mask=False)

    def split_watereros(self):
        """Split the watereros raster in an erosion and a deposition raster.

        In ``self.modeloutput.watereros_kg``, negative values are erosion and
        positive values are deposition. Both rasters hold positive values (kg)
        and zero elsewhere; nodata pixels remain nodata. The rasters are
        written to ``self.postprocessing_folder`` and set as:

        - :attr:`erosion`: ``Erosion_kg.rst``, ``-watereros`` where
          ``watereros < 0``
        - :attr:`deposition`: ``Deposition_kg.rst``, ``watereros`` where
          ``watereros > 0``
        """
        arr_watereros = self.modeloutput.watereros_kg.arr
        nodata = self.rp.nodata
        if pd.isna(nodata):
            valid = ~np.isnan(arr_watereros)
        else:
            valid = arr_watereros != nodata

        rasters = {
            "erosion": ("Erosion_kg.rst", np.clip(-arr_watereros, 0, None)),
            "deposition": ("Deposition_kg.rst", np.clip(arr_watereros, 0, None)),
        }
        for attr_name, (filename, arr) in rasters.items():
            arr = np.where(valid, arr, nodata)
            rst_out = self.postprocessing_folder / filename
            write_arr_as_rst(arr, rst_out, "float32", self.rp.rasterio_profile)
            setattr(self, attr_name, rst_out)

    @property
    def sedi_out_cumulative(self):
        """Return the merged sedi_out and cumulative raster.

        If the raster does not exist yet, it is created via
        :meth:`merge_sedi_out_cumulative`, retaining all river segments.
        """
        if self._sedi_out_cumulative is None:
            self.merge_sedi_out_cumulative()
        return self._sedi_out_cumulative

    @sedi_out_cumulative.setter
    def sedi_out_cumulative(self, raster):
        """Set the merged sedi_out and cumulative raster.

        Parameters
        ----------
        raster: pathlib.Path or str
            Path to an existing merged sedi_out and cumulative raster.
        """
        if self.mask is None:
            self.mask = self.modelinput.mask.file_path
        self._sedi_out_cumulative = self.raster_factory(raster, flag_mask=False)

    def merge_sedi_out_cumulative(self, segments_to_retain=None):
        """Merge the sedi_out and cumulative raster in one sediment flux raster.

        ``self.modeloutput.sedi_out`` holds the outgoing sediment of every land
        pixel and is zero in river pixels. ``self.modeloutput.cumulative``
        holds the cumulative sediment load in every river pixel and is zero
        on land. The sum of both gives one raster (kg) following the sediment
        from the land pixels through the river network. Nodata pixels of
        ``sedi_out`` remain nodata. The raster is written to
        ``SediOut_cumulative_kg.rst`` in ``self.postprocessing_folder`` and
        set as :attr:`sedi_out_cumulative`.

        Parameters
        ----------
        segments_to_retain: list, optional
            River segment ids (see ``self.modelinput.riversegments``) for which
            the cumulative sediment load is retained. River pixels of other
            segments get value zero. Default None, retaining all segments.
        """
        arr_sedi_out = self.modeloutput.sedi_out.arr
        arr_cumulative = self.modeloutput.cumulative.arr
        nodata = self.rp.nodata
        if pd.isna(nodata):
            valid = ~np.isnan(arr_sedi_out)
            valid_cumulative = ~np.isnan(arr_cumulative)
        else:
            valid = arr_sedi_out != nodata
            valid_cumulative = arr_cumulative != nodata

        if segments_to_retain is not None:
            arr_segments = self.modelinput.riversegments.arr
            valid_cumulative &= np.isin(arr_segments, segments_to_retain)

        arr = np.where(valid, arr_sedi_out, 0) + np.where(
            valid_cumulative, arr_cumulative, 0
        )
        arr = np.where(valid, arr, nodata)
        rst_out = self.postprocessing_folder / "SediOut_cumulative_kg.rst"
        write_arr_as_rst(arr, rst_out, "float32", self.rp.rasterio_profile)

        self.sedi_out_cumulative = rst_out

    def _element_ids(self, elements):
        """Return the element id per pixel of the model grid.

        See :meth:`calculate_sediment_balance` for the definition of an element
        for a raster and vector factory object.

        Parameters
        ----------
        elements: AbstractRaster or AbstractVector
            Raster factory object holding the element id per pixel or polygon
            vector factory object with an ``id`` column.

        Returns
        -------
        arr_ids: numpy.ndarray
            Element id per pixel (int64), zero for pixels outside an element.
        valid: numpy.ndarray
            Boolean array, True for pixels in an element.
        """
        nodata = self.rp.nodata
        if hasattr(elements, "geodata"):
            gdf = elements.geodata
            if "id" not in gdf.columns:
                msg = "Vector must contain an 'id' column."
                raise ValueError(msg)
            # only polygons with a positive id are elements
            gdf = gdf[gdf["id"] > 0]
            if gdf.empty:
                msg = "No polygons with a positive id found in the vector."
                raise ValueError(msg)
            arr_ids = self.vector_factory(gdf, "Polygon").rasterize(
                self.modelinput.mask.file_path,
                self.epsg,
                col="id",
                dtype_raster="integer",
                gdal=False,
            )
        elif hasattr(elements, "arr"):
            arr_ids = np.asarray(elements.arr)
            if elements is getattr(self.modelinput, "_buffers", None):
                arr_ids = np.where(arr_ids > 2**14, arr_ids - 2**14, arr_ids)
            if elements is getattr(self.modelinput, "_compositelanduse", None):
                max_id = np.iinfo(np.int16).max
                if np.nanmax(arr_ids) >= max_id:
                    msg = (
                        f"The maximum parcel id ({max_id}, int16) is reached in "
                        "the composite landuse raster: parcel ids are probably "
                        "recycled, so multiple parcels can have the same id. The "
                        "sediment balance per parcel is therefore probably not "
                        "trustworthy. Future development is needed to support "
                        "catchments with parcel id recycling."
                    )
                    warnings.warn(msg)
        else:
            msg = (
                "'elements' must be a raster (AbstractRaster) or vector "
                "(AbstractVector) factory object."
            )
            raise TypeError(msg)

        # only pixels with a positive id belong to an element
        arr_ids = np.asarray(arr_ids, dtype=np.float64)
        valid = np.isfinite(arr_ids) & (arr_ids > 0)
        if not pd.isna(nodata):
            valid &= arr_ids != nodata
        if elements is getattr(self, "_vct_grass_strips", None):
            # only the pixels that are grass strip in the model
            arr_landuse = np.asarray(self.modelinput.compositelanduse.arr)
            valid &= arr_landuse == -6
        if not np.any(valid):
            msg = "No elements (positive ids) found."
            raise ValueError(msg)
        arr_ids = np.where(valid, arr_ids, 0).astype(np.int64)

        return arr_ids, valid

    def _store_element_results(
        self, elements, df, attribute_name, replace_columns=frozenset()
    ):
        """Store results per element on a raster or vector factory object.

        For a vector factory object, the columns of ``df`` are added to
        ``elements.geodata`` (matched on ``id``), which is written to
        ``elements.file_path``. Columns of ``df`` and ``replace_columns``
        already present in the geodata (e.g. from an earlier run) are
        replaced. For a raster factory object, ``df`` is stored as attribute
        ``attribute_name`` of ``elements``.

        Parameters
        ----------
        elements: AbstractRaster or AbstractVector
            Raster or vector factory object.
        df: pandas.DataFrame
            Results with an ``id`` column.
        attribute_name: str
            Attribute name to store ``df`` on a raster factory object.
        replace_columns: set, optional
            Additional columns to remove from the geodata.
        """
        if hasattr(elements, "geodata"):
            columns = (set(replace_columns) | set(df.columns)) - {"id"}
            gdf = elements.geodata.drop(columns=list(columns), errors="ignore")
            elements.geodata = gdf.merge(
                df.astype({"id": gdf["id"].dtype}), on="id", how="left"
            )
            file_path = getattr(elements, "file_path", None)
            if file_path is not None:
                self._unlink_vector_dataset(file_path)
                elements.geodata.to_file(file_path, spatial_index="YES")
        else:
            setattr(elements, attribute_name, df)

    def _sediment_balance(self, arr_ids, valid):
        """Compute the sediment balance per element of an element id raster.

        See :meth:`calculate_sediment_balance` for the definition of the
        sediment balance and its columns.

        Parameters
        ----------
        arr_ids: numpy.ndarray
            Element id per pixel (int64), zero for pixels outside an element.
        valid: numpy.ndarray
            Boolean array, True for pixels in an element.

        Returns
        -------
        df_balance: pandas.DataFrame
            One row per element, sorted on ``id``.
        """
        nodata = self.rp.nodata
        arr_sedi_out = _raster_values(self.modeloutput.sedi_out.arr, nodata)
        arr_sewer_in = _raster_values(self.modeloutput.sewer_in.arr, nodata)
        arr_sedi_export = _raster_values(self.modeloutput.sedi_export.arr, nodata)

        # sediment carried by every routing arrow (routing is 1-based)
        df_routing = self.modeloutput.routing
        rows_source = df_routing["row"].to_numpy() - 1
        cols_source = df_routing["col"].to_numpy() - 1
        ids_source = arr_ids[rows_source, cols_source]
        sedi_out_source = arr_sedi_out[rows_source, cols_source]
        lst_arrows = []
        for i in (1, 2):
            cond = (
                (df_routing[f"target{i}col"] != -99) & (df_routing[f"part{i}"] > 0)
            ).to_numpy()
            ids_target = arr_ids[
                df_routing.loc[cond, f"target{i}row"].to_numpy() - 1,
                df_routing.loc[cond, f"target{i}col"].to_numpy() - 1,
            ]
            lst_arrows.append(
                pd.DataFrame(
                    {
                        "id_source": ids_source[cond],
                        "id_target": ids_target,
                        "sedi": sedi_out_source[cond]
                        * df_routing.loc[cond, f"part{i}"].to_numpy(),
                    }
                )
            )
        df_arrows = pd.concat(lst_arrows, ignore_index=True)

        # select arrows crossing an element border
        df_arrows = df_arrows[df_arrows["id_source"] != df_arrows["id_target"]]
        sedi_in = df_arrows.groupby("id_target")["sedi"].sum()
        sedi_out = df_arrows.groupby("id_source")["sedi"].sum()

        df_pixels = pd.DataFrame(
            {
                "id": arr_ids[valid],
                "sewer_in": arr_sewer_in[valid],
                "sedi_exp": arr_sedi_export[valid],
                "gross_depo": _raster_values(self.deposition.arr, nodata)[valid],
                "gross_eros": _raster_values(self.erosion.arr, nodata)[valid],
            }
        )
        df_balance = df_pixels.groupby("id").agg(
            npixels=("sewer_in", "size"),
            sewer_in=("sewer_in", "sum"),
            sedi_exp=("sedi_exp", "sum"),
            gross_depo=("gross_depo", "sum"),
            gross_eros=("gross_eros", "sum"),
        )
        df_balance["area"] = df_balance["npixels"] * self.rp.resolution**2
        df_balance["sedi_in"] = sedi_in.reindex(df_balance.index, fill_value=0.0)
        df_balance["sedi_out"] = sedi_out.reindex(df_balance.index, fill_value=0.0)
        netto = (
            df_balance["sedi_in"]
            - df_balance["sedi_out"]
            - df_balance["sewer_in"]
            - df_balance["sedi_exp"]
        )
        df_balance["deposition"] = netto.clip(lower=0.0)
        df_balance["erosion"] = (-netto).clip(lower=0.0)
        df_balance["eSTE"] = estimate_ste(
            df_balance["sedi_in"].where(df_balance["sedi_in"] > 0),
            df_balance["sedi_out"],
        )

        return df_balance.reset_index()[
            [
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
        ]

    def calculate_sediment_balance(self, elements, compute_priority=None):
        """Compute the sediment balance per element.

        An element is a group of pixels with the same id. Only positive ids
        are considered: pixels (or polygons) with a zero, negative or nodata id
        do not belong to an element. The sediment flowing in and out of an
        element is derived from the routing arrows that cross the element
        border (source id != target id): every arrow carries the ``sedi_out``
        of its source pixel multiplied by its ``part``. Next to this netto
        erosion and deposition, the gross erosion and deposition are the sums
        of the erosion and deposition of all pixels in the element
        (:attr:`erosion` and :attr:`deposition`, created via
        :meth:`split_watereros` if not yet available).

        Parameters
        ----------
        elements: AbstractRaster or AbstractVector
            Raster factory object holding the element id per pixel (e.g.
            ``self.modelinput.buffers``) or polygon vector factory object with
            an ``id`` column (e.g. ``self.vct_grass_strips``). A vector is
            rasterized on the model grid first, in the same way as grass strips
            and buffers are rasterized for a scenario (see
            :meth:`pywatemsedem.geo.vectors.AbstractVector.rasterize`), i.e.
            every pixel touched by a polygon belongs to the polygon. For
            ``self.modelinput.buffers``, the buffer body pixels (buffer id +
            2^14) are part of the buffer. For ``self.vct_grass_strips``, only
            the pixels that are grass strip in
            ``self.modelinput.compositelanduse`` (value -6) are part of a grass
            strip, i.e. not the pixels where the model gives priority to
            another landuse (e.g. infrastructure or river). Grass strips
            without such pixels get no sediment balance (nan).
        compute_priority: str, optional
            Sediment balance variable to prioritize the elements on, sorted
            from highest to lowest (e.g. ``"deposition"`` or ``"eSTE"``), and
            for which the cumulative sum ``cum_sum`` and cumulative
            distribution ``cdf`` (%) are added. Only positive values
            contribute to ``cum_sum`` and ``cdf``, which are nan for the other
            elements. If not given, the elements are sorted on ``id``.

        Returns
        -------
        df_balance: pandas.DataFrame
            One row per element, with the columns:

            - *id* (int): element id
            - *npixels* (int): number of pixels of the element
            - *area* (float): area of the element (m²)
            - *sedi_in* (float): sediment flowing into the element, i.e.
              carried by the routing arrows from pixels outside the element to
              pixels in the element (kg)
            - *sedi_out* (float): sediment flowing out of the element, i.e.
              carried by the routing arrows from pixels in the element to
              pixels outside the element (kg)
            - *sewer_in* (float): sediment entering the sewer in the element
              (kg)
            - *sedi_exp* (float): sediment exported to the river in the
              element (kg), abbreviated to fit the 10-character limit of
              shapefile field names
            - *deposition* (float): ``sedi_in - sedi_out - sewer_in -
              sedi_exp`` if positive, else zero (kg)
            - *erosion* (float): ``sedi_out + sewer_in + sedi_exp -
              sedi_in`` if positive, else zero (kg)
            - *gross_depo* (float): sum of the deposition of all pixels in the
              element (kg)
            - *gross_eros* (float): sum of the erosion of all pixels in the
              element (kg)
            - *eSTE* (float): estimated sediment trapping efficiency (%), see
              :func:`pywatemsedem.grasstrips.estimate_ste`, nan if ``sedi_in``
              is zero
            - *cum_sum* (float): cumulative sum of ``compute_priority``, only
              if ``compute_priority`` is given
            - *cdf* (float): ``cum_sum`` as percentage of the total of
              ``compute_priority`` (%), only if ``compute_priority`` is given

        Notes
        -----
        For a raster factory object, ``df_balance`` is stored as
        ``elements.df_sediment_balance``. For a vector factory object, the
        columns of ``df_balance`` are added to ``elements.geodata``, which is
        written to ``elements.file_path``.

        Parcel ids in ``self.modelinput.compositelanduse`` are limited to the
        int16 maximum (32767). If this maximum is reached, parcel ids are
        probably recycled, so multiple parcels can have the same id, and a
        warning is raised.
        """
        arr_ids, valid = self._element_ids(elements)
        df_balance = self._sediment_balance(arr_ids, valid)

        if compute_priority is None:
            df_balance = df_balance.sort_values("id")
        elif compute_priority in df_balance.columns:
            df_balance = df_balance.sort_values(compute_priority, ascending=False)
            # only positive values contribute to the cumulative distribution
            values = df_balance[compute_priority].where(
                df_balance[compute_priority] > 0
            )
            df_balance["cum_sum"] = values.cumsum()
            df_balance["cdf"] = 100 * df_balance["cum_sum"] / values.sum()
        else:
            msg = (
                f"'compute_priority' must be one of {df_balance.columns.tolist()}, "
                f"not '{compute_priority}'."
            )
            raise ValueError(msg)
        df_balance = df_balance.reset_index(drop=True)

        # sediment balance columns from an earlier run are replaced
        self._store_element_results(
            elements,
            df_balance,
            "df_sediment_balance",
            replace_columns={"cum_sum", "cdf"},
        )

        return df_balance

    def summarize_model_input(self, vct_parcels=None, vct_grass_strips=None):
        """Summarize the catchment and its landuse as used by the model.

        By default, the statistics are computed with the model input rasters
        (``self.modelinput.mask`` and ``self.modelinput.compositelanduse``).
        If a parcels or grass strips vector is given, the parcel and grass
        strip statistics are computed with the polygons clipped to the
        catchment (``self.modelinput.vct_mask``), which is more precise than
        counting pixels. Statistics that need attribute information are only
        computed when the corresponding vector is given, otherwise they are NaN
        and a warning is logged.

        The summary is written to ``model_input_summary.csv`` in
        ``self.postprocessing_folder``.

        Parameters
        ----------
        vct_parcels: str or pathlib.Path, optional
            Parcels vector file. Only polygons with ``LANDUSE`` -9999
            (agricultural land) are considered parcels, if the column is
            present. A ``ntkerend`` column (1 for parcels with non-inversion
            tillage) is needed to compute *n_parcels_ntkerend*.
        vct_grass_strips: str or pathlib.Path, optional
            Grass strips vector file. Defaults to ``self.vct_grass_strips`` if
            set.

        Returns
        -------
        pandas.DataFrame
            One row per statistic, with the columns *statistic*, *value* and
            *unit* (``ha``, ``%`` or ``-`` for counts). The statistics are:

            - *catchment_area* (float): area of the catchment (ha), from the
              mask raster.
            - *n_parcels* (int): number of agricultural parcels, from
              ``vct_parcels`` if given, otherwise the number of parcel ids in
              the composite landuse raster.
            - *parcel_area* (float): area of the agricultural parcels (ha), from
              ``vct_parcels`` if given, otherwise from the raster.
            - *rel_parcel_area* (float): share of ``parcel_area`` in the
              catchment area (%).
            - *n_parcels_ntkerend* (float): number of parcels with
              non-inversion tillage, requires ``vct_parcels``.
            - *n_grass_strips* (float): number of grass strips, requires
              ``vct_grass_strips``.
            - *grass_strip_area* (float): area of the grass strips (ha), from
              ``vct_grass_strips`` if given, otherwise from the raster
              (landuse -6).
            - *river_area*, *infrastructure_area*, *forest_area*,
              *meadow_area*, *open_water_area* (float): area of the landuse
              classes -1 to -5 in the composite landuse raster (ha).
            - *rel_<area>* (float): share of every area above (except the
              catchment area) in the catchment area (%).

            If the parcel or grass strip areas are computed with the vectors,
            the relative areas do not exactly sum up to 100 %.
        """
        pixel_area_ha = self.rp.resolution**2 / 10000.0
        arr_mask = self.modelinput.mask.arr == 1
        arr_landuse = self.modelinput.compositelanduse.arr[arr_mask]
        arr_parcels = arr_landuse[arr_landuse > 0]

        summary = {
            "catchment_area": np.sum(arr_mask) * pixel_area_ha,
            "n_parcels": np.unique(arr_parcels).size,
            "parcel_area": arr_parcels.size * pixel_area_ha,
            "n_parcels_ntkerend": np.nan,
            "n_grass_strips": np.nan,
            "grass_strip_area": np.sum(arr_landuse == -6) * pixel_area_ha,
        }
        landuse_classes = {
            "river": -1,
            "infrastructure": -2,
            "forest": -3,
            "meadow": -4,
            "open_water": -5,
        }
        for name, value in landuse_classes.items():
            summary[f"{name}_area"] = np.sum(arr_landuse == value) * pixel_area_ha

        missing = []
        if vct_parcels is not None:
            gdf_parcels = self._clip_to_catchment(gpd.read_file(vct_parcels))
            if "LANDUSE" in gdf_parcels.columns:
                gdf_parcels = gdf_parcels[gdf_parcels["LANDUSE"] == -9999]
            summary["n_parcels"] = len(gdf_parcels)
            summary["parcel_area"] = gdf_parcels.area.sum() / 10000.0
            if "ntkerend" in gdf_parcels.columns:
                summary["n_parcels_ntkerend"] = np.sum(gdf_parcels["ntkerend"] == 1)
            else:
                missing.append("n_parcels_ntkerend ('ntkerend' not in vct_parcels)")
        else:
            missing.append("n_parcels_ntkerend (requires vct_parcels)")

        if vct_grass_strips is not None:
            gdf_grass_strips = gpd.read_file(vct_grass_strips)
        elif self.vct_grass_strips is not None:
            gdf_grass_strips = self.vct_grass_strips.geodata
        else:
            gdf_grass_strips = None
            missing.append("n_grass_strips (requires vct_grass_strips)")
        if gdf_grass_strips is not None:
            gdf_grass_strips = self._clip_to_catchment(gdf_grass_strips)
            summary["n_grass_strips"] = len(gdf_grass_strips)
            summary["grass_strip_area"] = gdf_grass_strips.area.sum() / 10000.0

        if missing:
            logger.warning(f"Could not compute: {', '.join(missing)}.")

        rows = []
        for name, value in summary.items():
            if name.endswith("_area"):
                rows.append((name, value, "ha"))
                # relative area next to every area
                if name != "catchment_area":
                    relative = value / summary["catchment_area"] * 100
                    rows.append((f"rel_{name}", relative, "%"))
            else:
                rows.append((name, value, "-"))
        df = pd.DataFrame(rows, columns=["statistic", "value", "unit"])
        df.to_csv(self.postprocessing_folder / "model_input_summary.csv", index=False)
        return df

    def _clip_to_catchment(self, gdf):
        """Clip polygons to the catchment polygon (``self.modelinput.vct_mask``).

        Polygons outside the catchment are removed.

        Parameters
        ----------
        gdf: geopandas.GeoDataFrame
            Polygon vector data.

        Returns
        -------
        geopandas.GeoDataFrame
            Polygons clipped to the catchment.
        """
        if gdf.crs is not None and gdf.crs.to_epsg() != int(self.epsg):
            gdf = gdf.to_crs(epsg=int(self.epsg))
        gdf = gpd.clip(gdf, self.modelinput.vct_mask.geodata)
        return gdf[~gdf.is_empty & (gdf.area > 0)]

    # ========================================================================
    # TODO: PostProcess CLASS METHODS NOT YET USED BY postprocess.ipynb
    # ========================================================================
    # The following PostProcess class methods are implemented but not called
    # (directly or indirectly) by postprocess.ipynb. These are reserved for
    # future workflow extensions or advanced use cases.
    #
    # - split_sewerin
    # - intersect_sedi_outparcels_with_subcatchments

    def split_sewerin(self, scenario_label):
        """Split the sewerin raster with the sewer_id raster.

        See :func:`pywatemsedem.postprocess.split_endpoints_in_raster`

        Parameters
        ----------
        scenario_label : int or str
            Scenario label (used for output file naming).

        Returns
        -------
        tuple
            ``(rst_sewers, rst_ditches)`` file paths.
        """

        rst_sewers = (
            Path(self.postprocessing_folder)
            / f"endpoints_in_sewers_s{scenario_label}.rst"
        )
        rst_ditches = (
            Path(self.postprocessing_folder)
            / f"endpoints_in_ditches_s{scenario_label}.rst"
        )

        split_endpoints_in_raster(
            self.files["rst_endpoints_id"],
            self.files["rst_endpoints"],
            rst_sewers,
            rst_ditches,
        )
        return rst_sewers, rst_ditches

    def intersect_sedi_outparcels_with_subcatchments(
        self, rst_subcatchment_sinks, df_sedi_out_parcel
    ):
        """Find the intersection between the subcatchments of the sinks and the
        parcels that lie within these subcatchments.

        The sedi_out_parcel map is used to identify the sediment exported out
        of a parcel.

        Parameters
        ----------
        rst_subcatchment_sinks: str or pathlib.Path
            File path of the subcatcmsinks raster
        df_sedi_out_parcel: pandas.DataFrame
            DataFrame of the sedi_out parcel map. This map holds
            for every pixel the total amount of sediment
            that is transported outside the parcel in which the parcel lies.
        """
        arr_subcatchments, profile = load_raster(rst_subcatchment_sinks)
        df_subcatchments = raster_array_to_pandas_dataframe(arr_subcatchments, profile)

        # remove pixels with value nodata and zero
        cond = (df_subcatchments["val"] != profile["nodata"]) & (
            df_subcatchments["val"] != 0
        )
        df_subcatchments = df_subcatchments[cond]
        # merge with sedi_out defined per parcel
        df_subcatchments = df_subcatchments.merge(
            df_sedi_out_parcel[["col", "row", "lnduSource"]],
            on=["col", "row"],
            how="left",
        )
        # get ids of parcels (lndSource, not equal to none, np.nan)
        cond = ~df_subcatchments["lnduSource"].isnull()
        unique_ids = df_subcatchments.loc[cond, "lnduSource"].unique()

        #  set pixels that have no parcel_id (lnduSource) within the
        #  unique_ids list to nodata
        cond = df_sedi_out_parcel["lnduSource"].isin(unique_ids)
        df_sedi_out_parcel.loc[~cond, "SediOut"] = profile["nodata"]

        # write to disk
        self.postprocessing_folder / "SedoutSinks.tif"
        profile["driver"] = "GTiff"

        arr_sedi_out = raster_dataframe_to_arr(
            df_sedi_out_parcel, profile, "SediOut", np.float32
        )

        write_arr_as_rst(
            arr_sedi_out,
            self.rst_sinks,
            "float32",
            profile,
        )


def _raster_values(arr, nodata):
    """Return ``arr`` as float64 with nodata and non-finite values set to zero.

    Parameters
    ----------
    arr: numpy.ndarray
        Raster values.
    nodata: float
        Nodata value of the raster.

    Returns
    -------
    numpy.ndarray
        Raster values, zero for nodata and non-finite values.
    """
    arr = np.asarray(arr, dtype=np.float64)
    invalid = ~np.isfinite(arr)
    if not pd.isna(nodata):
        invalid |= arr == nodata
    return np.where(invalid, 0.0, arr)


def _replace_infinite_values(gdf, column):
    """Return a copy of ``gdf`` with infinite values in ``column`` set to NaN.

    Infinite values (e.g. an efficiency of a grass strip without incoming
    sediment) cannot be mapped on a colormap. As NaN, they are not drawn.

    Parameters
    ----------
    gdf: geopandas.GeoDataFrame
        Vector data to plot.
    column: str
        Column used for value-based coloring.

    Returns
    -------
    geopandas.GeoDataFrame
        ``gdf`` itself if ``column`` is not a float column or holds no infinite
        values, otherwise a copy with infinite values replaced by NaN.
    """
    if not pd.api.types.is_float_dtype(gdf[column]):
        return gdf
    cond_infinite = np.isinf(gdf[column])
    if not cond_infinite.any():
        return gdf
    gdf = gdf.copy()
    gdf.loc[cond_infinite, column] = np.nan
    return gdf


def _convert_rst_sinks_to_vct(raster, vct_out, kind, epsg="EPSG:31370"):
    """Convert a sinks raster to a point vector file.

    A sinks raster is defined as a raster holding captured sediment loads in kg
    (i.e. ``sewer_in``, ``sedi_export``). Every pixel with a load of at least
    0.001 ton becomes a point (see
    :func:`pywatemsedem.geo.rasters.AbstractRaster.to_points`), holding the
    load in ton (``sediment``), the kind of sink (``type``) and the cumulative
    load (``cumsum``, ton) and percentage (``cumperc``) from the highest to the
    lowest load.

    Parameters
    ----------
    raster: pywatemsedem.geo.rasters.AbstractRaster
        Raster factory object of the sinks raster (kg).
    vct_out: str or pathlib.Path
        File path of the output point vector shapefile.
    kind: str
        'sewer' or 'river'
    epsg: str or int, default "EPSG:31370"
        EPSG code for the output vector CRS.
    """
    if kind not in ["river", "sewer"]:
        raise KeyError(f"{kind} of sink not in known.")

    gdf_out = raster.to_points(column="sediment").drop(columns=["row", "col"])
    gdf_out = gdf_out.set_crs(epsg, allow_override=True)
    gdf_out["type"] = kind
    # convert from kg to ton
    gdf_out["sediment"] = np.round(gdf_out["sediment"].astype(np.float64) / 1000, 3)
    # Drop very small sink loads that round to near-zero ton values.
    gdf_out = gdf_out.loc[gdf_out["sediment"] >= 0.001].copy()
    gdf_out = gdf_out.sort_values("sediment", ascending=False, kind="stable")
    gdf_out["cumsum"] = gdf_out["sediment"].cumsum()
    if gdf_out.empty:
        gdf_out["cumperc"] = pd.Series(dtype=float)
    else:
        gdf_out["cumperc"] = (gdf_out["cumsum"] / (gdf_out["sediment"].sum())) * 100
    gdf_out = gdf_out.reset_index(drop=True)
    gdf_out.to_file(vct_out, spatial_index="YES")


def couple_sedi_out_routing(vct_routing, rst_sedi_out, epsg, cols_out=None):
    """Couple the sedi_out raster values to the vector routing file

    Parameters
    ----------
    vct_routing: str or pathlib.Path
        File path of vector routing, see
        :func:`pywatemsedem.io.modeloutput.make_routing_vct`
    rst_sedi_out: str or pathlib.Path
        File path WaTEM/SEDEM output raster 'SediOut_kg.rst'
    epsg: str
        Format "EPSG:XXXXX"
    cols_out: list, optional
        Columns to output

    Returns
    -------
    gdf_routing: geopandas.GeoDataFrame
        Loaded vector file, for format
        see :func:`pywatemsedem.io.modeloutput.make_routing_vct`. Columns
        added:

        - *sedi_out* (float): sediment carried by this specific arrow, i.e. the
          total sediment leaving the source pixel multiplied by ``part``.
    """
    gdf_routing = gpd.read_file(vct_routing)

    # load sedOut
    arr_sedi_out, profile = load_raster(rst_sedi_out)
    df_sedi_out = raster_array_to_pandas_dataframe(arr_sedi_out, profile)
    df_sedi_out["sedi_out"] = df_sedi_out["val"].values

    # merge sedi_out to routing
    gdf_routing = gdf_routing.merge(
        df_sedi_out[["col", "row", "sedi_out"]], on=["col", "row"], how="left"
    )

    # Each row is a single (source -> target) arrow; sedi_out on the raster is
    # the total leaving the source pixel, so multiply by 'part' to get the
    # amount carried by this arrow specifically.
    gdf_routing["sedi_out"] = gdf_routing["sedi_out"] * gdf_routing["part"]

    gdf_routing = gdf_routing.set_crs(epsg, allow_override=True)

    if cols_out is not None:
        gdf_routing = gdf_routing[cols_out]

    return gdf_routing


def _priority_valid_mask(arr_sedi_out, nodata):
    """Return mask of valid source cells for priority selection.

    Parameters
    ----------
    arr_sedi_out : numpy.ndarray
        Sediment output array.
    nodata : float
        Nodata value for the array.

    Returns
    -------
    numpy.ndarray
        Boolean mask of valid (non-nodata) cells.
    """
    return ~np.isnan(arr_sedi_out) if pd.isna(nodata) else arr_sedi_out != nodata


# ============================================================================
# TODO: MODULE-LEVEL FUNCTIONS NOT YET USED BY postprocess.ipynb
# ============================================================================
# The following module-level functions are implemented but not called
# (directly or indirectly) by postprocess.ipynb. These are reserved for
# future workflow extensions or advanced use cases.
#
# - split_endpoints_in_raster
# - get_stats_ktc
# - get_stats_cfactor


def split_endpoints_in_raster(
    rst_endpoints_id, rst_endpoints_in, rst_id1, rst_id2, ton=False
):
    """Split the endpoints raster (sewer_in WaTEM/SEDEM definition) file for each
    endpoints id present in the endpoints_id raster.

    The endpoints are split according to 1: the sewers and 2: the ditches.

    Parameters
    ----------
    rst_endpoints_id: str or pathlib.Path
        File path of sewer_id raster. This raster holds the values 1 and 2
    rst_endpoints_in: str or pathlib.Path
        File path of sewer_in raster. This raster holds the sediment transport values
        for every pixel defined with a 1 or 2.
    rst_id1: str of pathlib.Path
        File path of output raster with id equal to one.
    rst_id2: str of pathlib.Path
        File path of output raster with id equal to two.
    ton: bool, default False
        Convert to ton (True)

    Returns
    -------
    sum_id1: float
        Total sediment load in id1
    sum_id2: float
        Total sediment load in id2

    Note
    ----
    Note that sewers in WaTEM/SEDEM are endpoints in pywatemsedem, such to make a
    distinction between sewers and ditches in pywatemsedem.
    """

    # load sewer id's and sewer in (kg per pixel)
    arr_sewer_id, profile = load_raster(rst_endpoints_id)
    arr_sewer_in, _ = load_raster(rst_endpoints_in)

    # sewers
    arr = np.where(arr_sewer_id == 1, arr_sewer_in, float(profile["nodata"])).astype(
        np.float32
    )
    if ton:
        arr[arr != profile["nodata"]] = arr[arr != profile["nodata"]] / 1000
    write_arr_as_rst(arr, rst_id1, "float32", profile)
    sum_id1 = np.sum(arr[arr != profile["nodata"]])

    # ditches
    arr = np.where(arr_sewer_id == 2, arr_sewer_in, float(profile["nodata"])).astype(
        np.float32
    )
    if ton:
        arr[arr != profile["nodata"]] = arr[arr != profile["nodata"]] / 1000
    write_arr_as_rst(arr, rst_id2, "float32", profile)
    sum_id2 = np.sum(arr[arr != profile["nodata"]])

    return sum_id1, sum_id2


def get_stats_ktc(rst_ktc, rst_prckrt):
    """Get statistics ktc-raster for specific land-uses

    The mean and  standard deviation of the ktc raster is computed,
    for the lande-use 'agriculture' and 'grass strips'.

    Parameters
    ----------
    rst_ktc: str or pathlib.Path
        File path of ktc raster.
    rst_prckrt: str or pathlib.Path
        File path WaTEM/SEDEM 'perceelskaart' raster

    Returns
    -------
    output: dictionary
        Dictionary with statistics of ktc for all agriculture and grass strip (gs)
        pixels. Keys:

        - *mean_ktc_agr* (float): mean ktc value of all agriculture pixels.
        - *std_ktc_agr* (float): standard deviation of all agriculture pixels.
        - *mean_ktc_gs* (float): median ktc value of all grass strip pixels.
        - *std_ktc_gs* (float): standard deviation of all grass strip pixels.
    """
    output = {}

    arr_prckrt, _ = load_raster(rst_prckrt)
    arr_ktc, _ = load_raster(rst_ktc)

    cond = arr_prckrt > 0
    output["mean_ktc_agr"] = np.median(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan
    output["std_ktc_agr"] = np.std(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan

    cond = arr_prckrt == -6
    output["mean_ktc_gs"] = np.mean(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan
    output["std_ktc_gs"] = np.std(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan

    return output


def get_stats_cfactor(rst_cfactor, rst_prckrt):
    """Get statistics ktc-raster for specific land-uses

    The mean and standard deviation of the cfactor raster is computed,
    for the lande-use 'agriculture' and 'grass strips.

    Parameters
    ----------
    rst_cfactor: str or pathlib.Path
        File path of ktc raster.
    rst_prckrt: str or pathlib.Path
        File path of WaTEM/SEDEM 'perceelskaart' raster

    Returns
    -------
    output: dictionary
        Dictionary with statistics of ktc for all agriculture and grass strip (gs)
        pixels. Keys:

        - *mean_cfactor_agr* (float): mean ktc value of all agriculture pixels.
        - *std_cfactor_agr* (float): standard deviation of all agriculture pixels.
        - *mean_cfactor_gs* (float): median ktc value of all grass strip pixels.
        - *std_cfactor_gs* (float): standard deviation of all grass strip pixels.
    """
    output = {}

    arr_prckrt, _ = load_raster(rst_prckrt)
    arr_ktc, _ = load_raster(rst_cfactor)

    cond = arr_prckrt > 0
    output["mean_cfactor_agr"] = np.mean(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan
    output["std_cfactor_agr"] = np.std(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan

    cond = arr_prckrt == -6
    output["mean_cfactor_gs"] = np.mean(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan
    output["std_cfactor_gs"] = np.std(arr_ktc[cond]) if np.sum(cond) != 0 else np.nan

    return output


def compute_netto_erosion_parcels(
    rst_prckrt,
    rst_watereros,
    rst_parcels_ids,
    resolution=20,
    fmap="results",
    flag_write=False,
    flag_join_vct_parcels=True,
):
    """Calculates the netto erosion for every parcel.

    Computes the netto erosion for every parcel by identifying the pixels
    netto erosion in a parcel and summing up these values. Netto erosion
    values are defined in the watereros raster, in which netto erosion is
    defined as a negative number, and netto deposition is defined as a
    positive number. Only negative numbers are considered for the
    computation of netto erosion.

    Parameters
    ----------
    rst_prckrt: string or pathlib.Path
        File path of the WaTEM/SEDEM modelinput perceelskaart, note that the
        parcels_ids are limited by int16 (for WaTEM/SEDEM Pascal)
    rst_watereros: string or pathlib.Path
        File path of the WaTEM/SEDEM modelouput watereros map
    rst_parcels_ids: string or pathlib.Path
        File path of the rasterfile holding the parcels_ids, not limited by
        int16
    resolution: int, default 20
    fmap: str, optional, default 'results'
        Output map
    flag_write: bool, default False
        Flag to indicate whether results should be written to disk
    flag_join_vct_parcels: bool, default True
        Join the results to the parcel shapefile.

    Returns
    -------
    df_netto_erosion: pandas.DataFrame
        DataFrame holding statistics for every parcel with the columns:

        - *sum_netto_erosion* (float): total netto erosion (ton/pixel/year)
        - *average_netto_erosion* (float): mean netto erosion (ton/ha/year)
        - *std_dev_netto_erosion* (float): standard deviation netto erosion
          (kg/pixel/year)
        - *arr_parcel* (float): area of parcel (ha)

    Note
    ----
    1. Two rasters of the WaTEM/SEDEM perceelskaart are feeded to this function. The
    first one is a int16, the other is float64. The float64 parcel id's are
    used over the int16, because they go higher in maximum value. This is
    relevant for doing the analysis on large catchments.

    2. For details on the computation of netto erosion per parcel, see
    :func:`pywatemsedem.postprocess.compute_netto_ero_prckrt`
    """

    # make output dir
    fmap = Path(fmap)
    fmap.mkdir(parents=True, exist_ok=True)

    # load data
    arr_prckrt, profile = load_raster(rst_prckrt)
    arr_parcels_ids, _ = load_raster(rst_parcels_ids)
    arr_watereros, _ = load_raster(rst_watereros)

    # compute netto erosion arr with statistics per parcel
    dict_netto_ero = compute_netto_ero_prckrt(
        arr_prckrt, arr_watereros, arr_parcels_ids, resolution
    )

    # transform to dataframe and write to disk
    df_netto_erosion = transform_dict_netto_erosion_to_df(dict_netto_ero)

    if flag_join_vct_parcels:
        rst_parcels_ids = Path(rst_parcels_ids)
        vct_prcln = rst_parcels_ids.parents[0] / (str(rst_parcels_ids.stem) + ".shp")
        gdf_prcln = gpd.read_file(vct_prcln)
        gdf_prcln = gdf_prcln.merge(
            df_netto_erosion, left_on="NR", right_on="prc_id", how="left"
        )
    else:
        gdf_prcln = None
    if flag_write:
        txt_out = fmap / ("netto_erosion.csv")
        df_netto_erosion.to_csv(txt_out)
        if flag_join_vct_parcels:
            vct_out = fmap / "netto_erosion_parcels.shp"
            gdf_prcln.to_file(vct_out, spatial_index="YES")

    return df_netto_erosion, gdf_prcln


def compute_netto_ero_prckrt(arr_prckrt, arr_watereros, arr_parcels_ids, resolution):
    """Calculates the netto erosion for every parcel.

    Compute the netto erosion for all parcels defined in the parcel raster.

        - Set all pixels where sedimentation (arr_watereros>0) in arr_prckrt
          occurs to zero.
        - Identify all pixels in arr_prckrt with the same parcel id.
        - Compute the sum, mean and standerd deviation of the netto erosion is
          computed for all selected pixels (only where erosion occurs) in the
          considered parcel.

    Parameters
    ----------
    arr_prckrt: numpy.ndarray
        WaTEM/SEDEM modelinput perceelskaart
    arr_watereros: numpy.ndarray
        WaTEM/SEDEM modelouput watereros map
    arr_parcels_ids: numpy.ndarray
        Array of raster format of parcels shapefile
    resolution: int
        Raster resolution

    Returns
    -------
    dict_netto_ero: dict
        {key:value} = {parcel_id:lst_statistics}

        - parcel id: int
        - lst_statistics: list containing of the following elements:

            - *total_netto_erosion* (float): total netto erosion (
              ton/pixel/year)
            - *mean_netto_erosion* (float): mean netto erosion (ton/ha/year)
            - *std_dev_netto_erosion* (float): standard deviation netto
              erosion (kg/pixel/year)
            - *arr_parcel* (float): area of parcel (ha)

    Note
    ----

    1. The watereros raster defines netto erosion and deposition. There are two cases
       that exist:

        - The total available sediment :math:`S_A` is smaller (or equal)
          than the transport capacity :math:`TC`. In this case **netto erosion** will
          occur at the rate of the mean annual soil rate (computed by RUSLE).
        - The available sediment :math:`S_A` is larger than the transport capacity
          :math:`TC`. If
          the incoming sediment :math:`S_i` is higher than :math:`TC` than
          **netto deposition** will
          occur :math:`S_i-TC`. If the :math:`S_i` is lower than :math:`TC` than
          **netto erosion** will occur at :math:`TC-S_i`

    2. The id's of the percelen raster is used to loop, and not the id's in the
    WaTEM/SEDEM perceelskaart. This format is used, as the end product should make
    statements on the level of parcels raster and not the 'WaTEM/SEDEM
    perceelskaart' (the parcels raster differs from the WaTEM/SEDEM perceelskaart,
    in the way it only contains information of parcels, and not other land
    covers).
    """
    prc_ids = np.unique(arr_parcels_ids)
    dict_netto_ero = {}

    condition_1 = np.ones(arr_prckrt.shape, dtype=bool)
    for i in [-6, -5, -2, -1]:
        condition_1 = np.where(arr_prckrt == i, False, condition_1)

    for prc_id in prc_ids:
        if prc_id != 0:
            # extract all forest, agriculture and grass land pixels
            condition = np.logical_and(arr_parcels_ids == prc_id, condition_1)

            arr_netto_ero_parcel = arr_watereros[condition]
            arr_netto_ero_parcel = np.where(
                arr_netto_ero_parcel < 0, arr_netto_ero_parcel, 0
            )
            if len(arr_netto_ero_parcel) > 0:
                dict_netto_ero[prc_id] = compute_netto_ero_parcel(
                    arr_netto_ero_parcel, resolution
                )
    return dict_netto_ero


def compute_netto_ero_parcel(arr_netto_erosion_parcel, resolution):
    """Compute netto erosion for one parcel.

    Compute the netto erosion for one parcel (only zero or non negative
    values). Negative values imply that no erosion or net deposition occurs.

    Parameters
    ----------
    arr_netto_erosion_parcel: numpy.ndarray
        Numpy array with netto erosion values (<=0) for pixels of one parcel
    resolution: int

    Returns
    -------
    list
        List with total, mean, std dev netto erosion for array, and area of
        the array

    Note
    ----

    1. The formula for the netto erosion per parcel (:math:`NE_{parcel}`) is
    the following

    .. math::

        NE_{parcel} = (1/n) sum_i^n (NE_i)/res^2

    with:
        - :math:`NE_i`: netto erosion for pixel :math:`i` (:math:`n` pixels in
          parcel) (ton/year). This netto erosion is derived from the watereros
          raster, in which positive values (deposition) are set to zero.
        - :math:`res`: model resulution (m).

    2. The array arr_netto_erosion_parcel can only contain non-positive
    numbers, as it only takes into account netto erosion.
    """
    if np.sum(arr_netto_erosion_parcel > 0) > 0:
        msg = (
            "Netto erosion parcels array contains positive values, this is"
            "not possible. Please redefine the netto erosion parcels array."
        )
        raise ValueError(msg)

    # kg/cell/year to ton/cell/year
    total_netto_erosion = np.sum(arr_netto_erosion_parcel) / 1000.0
    # kg/cel/year to ton/ha/year
    mean_netto_erosion = (
        np.mean(arr_netto_erosion_parcel) * 100.0**2 / resolution**2 / 1000.0
    )
    # kg/cell
    std_dev_netto_erosion = np.std(arr_netto_erosion_parcel)

    # compute area of parcel (ha)
    area = len(arr_netto_erosion_parcel.flatten()) / 100.0**2
    area_parcel = area * resolution**2

    return [total_netto_erosion, mean_netto_erosion, std_dev_netto_erosion, area_parcel]


def transform_dict_netto_erosion_to_df(dict_netto_ero):
    """
    Transform dictionary of netto erosion to a pandas dataframe format

    Parameters
    ----------
    dict_netto_ero: dict
        {key:value} = {parcel_id:lst_statistics}

        - parcel id: int
        - lst_statistics: list containing of the following elements:

            - *total_netto_erosion* (float): total netto erosion (
              ton/pixel/year)
            - *mean_netto_erosion* (float): mean netto erosion (ton/ha/year)
            - *std_dev_netto_erosion* (float): standard deviation netto
              erosion (kg/pixel/year)
            - *arr_parcel* (float): area of parcel (ha)

    Returns
    -------
    df_netto_erosion: pandas.DataFrame
        Holding statistics for every parcel according to dict_netto_ero
    """

    lst_columns = [
        "sum_netto_erosion",
        "average_netto_erosion",
        "std_dev_netto_erosion",
        "area_parcel",
    ]
    df_netto_erosion = pd.DataFrame.from_dict(
        dict_netto_ero, orient="index", columns=lst_columns
    )
    df_netto_erosion.index.name = "prc_id"

    return df_netto_erosion
