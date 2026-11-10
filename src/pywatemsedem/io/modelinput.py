from dataclasses import dataclass
from pathlib import Path

import matplotlib as mpl
import numpy as np
import pandas as pd
from matplotlib import colors

from pywatemsedem.geo.factory import Factory
from pywatemsedem.geo.rasterproperties import RasterProperties
from pywatemsedem.geo.utils import (
    check_raster_properties_raster_with_template,
    mask_array_with_val,
)
from pywatemsedem.io.ini import get_item_from_ini
from pywatemsedem.io.plots import (
    axes_creator,
    plot_continuous_raster,
    plot_discrete_raster,
    plot_landuse,
)
from pywatemsedem.io.valid import (
    valid_array_type,
    valid_boundaries,
    valid_nodata,
    valid_non_nan,
    valid_values,
)
from pywatemsedem.templates import InputFileName

IMPLEMENTED_RASTER_TYPES = [np.int16, np.int32, np.int64, np.float32, np.float64]
COLORMAP = "cividis"


@dataclass
class Modelinput(Factory):
    """Raster class with model inputs as attributes.

    Modelinput class serves the goal of automating the reading in, checking and
    visualisation of the input data of the WaTEM/SEDEM model.

    Attributes
    ----------
    mask : pathlib.Path or str
        Catchment mask raster or polygon.
    rivermask : pathlib.Path or str
        River mask raster.
    cfactor : pathlib.Path or str
        C-factor raster.
    buffers : pathlib.Path or str
        Buffers raster.
    dtm : pathlib.Path or str
        Digital terrain model raster.
    kfactor : pathlib.Path or str
        K-factor raster.
    ktc : pathlib.Path or str
        kTC raster.
    outlet : pathlib.Path or str
        Outlet raster.
    pfactor : pathlib.Path or str
        P-factor raster.
    compositelanduse : pathlib.Path or str
        Composite landuse raster.
    ptef : pathlib.Path or str
        Parcel trapping efficiency raster.
    riversegments : pathlib.Path or str
        River segments raster.
    riverrouting : pathlib.Path or str
        River routing raster.
    sewers : pathlib.Path or str
        Sewers raster.
    sewers_id : pathlib.Path or str
        Sewers id raster (type of endpoint per sewer pixel).
    upstream_segments : pathlib.Path or str
        Upstream segments table.
    adjacent_segments : pathlib.Path or str
        Adjacent segments table.
    ktil : pathlib.Path or str
        kTil raster.
    tillagedirection : pathlib.Path or str
        Tillage direction raster.
    orientedroughness : pathlib.Path or str
        Oriented roughness raster.
    ditches : pathlib.Path or str
        Ditches raster.
    dams : pathlib.Path or str
        Dams raster.
    cn : pathlib.Path or str
        Curve number raster.
    rainfall : pathlib.Path or str
        Rainfall table.
    """

    def __init__(self, ini, epsg):
        """Initialize the Modelinput instance.

        Parameters
        ----------
        ini : pathlib.Path
            Path to the ini file with model settings and input file paths of
            WaTEM-SEDEM.
        epsg : int
            See :class:`pywatemsedem.geo.RasterProperties`.
        """

        # inifile and modelinput folder
        self.ini = ini
        self.modelinputfolder = Path(
            get_item_from_ini(ini, "Working directories", "input directory", str)
        )

        template = self.modelinputfolder / get_item_from_ini(
            ini, "Files", "p factor map filename", str
        )
        rp = RasterProperties.from_template(template, epsg=epsg)
        resolution = rp.resolution
        nodata = rp.nodata

        # apply factory and set mask
        super().__init__(resolution, epsg, nodata, self.modelinputfolder)

        # Set rp AFTER super().__init__() since Factory.__init__ resets self._rp
        self.rp = rp

        self.mask = self.modelinputfolder / get_item_from_ini(
            ini, "Files", "shapefile catchment", str
        )

        # DATA
        self._rivermask = None
        self._cfactor = None  # attribute
        self._buffers = None
        self._dtm = None
        self._kfactor = None
        self._ktc = None
        self._outlet = None
        self._pfactor = None
        self._compositelanduse = None
        self._ptef = None
        self._riversegments = None
        self._riverrouting = None
        self._sewers = None
        self._sewers_id = None
        self._upstream_segments = None
        self._adjacent_segments = None

    @property
    def mask(self):
        """Return mask raster."""
        return super().mask

    @mask.setter
    def mask(self, mask):
        """Set mask raster and define a dedicated plotting function.

        Parameters
        ----------
        mask: pathlib.Path | str
            Raster or polygon mask file used to create the model mask.
        """
        Factory.mask.fset(self, mask)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the mask raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.mask.arr, self.mask.arr, self._nodata)
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, labels=["catchment"], *args, **kwargs
            )
            ax.set_title("Catchment mask")
            ax.set_facecolor("lightgray")

            return fig, ax

        self._mask.plot = plot
        self._mask.file_path = mask

    @property
    def rivermask(self):
        """Return the river mask raster.
        Not an actual input of the model,
        but a raster that can be derived from the river segments raster,
        useful for visualisation purposes.
        """
        if self._rivermask is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "river segment filename", str
            )
            self.rivermask = raster
        return self._rivermask

    @rivermask.setter
    def rivermask(self, raster):
        """Set the rivermask raster.
        Not an actual input of the model,
        but a raster that can be derived from the river segments raster,
        useful for visualisation purposes.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._rivermask = self.raster_factory(raster, flag_mask=False)
        self._rivermask.arr[self._rivermask.arr > 0] = 1
        self._rivermask.arr[self._rivermask.arr != 1] = self._nodata

        # checks
        valid_non_nan(self.rivermask.arr)
        valid_array_type(self.rivermask.arr, required_type=np.int16)
        valid_values(
            self.rivermask.arr[self.rivermask.arr != self._nodata],
            unique_values=[1],
        )
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the rivermask raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.rivermask.arr, self.mask.arr, self._nodata)
            arr[arr == self._nodata] = 0  # for plotting purposes
            fig, ax = plot_discrete_raster(
                fig,
                ax,
                arr,
                self.rp.bounds,
                labels=["catchment", "rivers"],
                *args,
                **kwargs,
            )
            ax.set_title("River mask (in context of the catchment mask)")
            ax.set_facecolor("lightgray")

            return fig, ax

        self._rivermask.plot = plot
        self._rivermask.file_path = raster

    @property
    def cfactor(self):
        """Return the C-factor raster.

        For documentation, see :ref:`here <watemsedem:cmap>`
        """
        if self._cfactor is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "c factor map filename", str
            )
            self.cfactor = raster
        return self._cfactor

    @cfactor.setter
    def cfactor(self, raster):
        """Set the C-factor raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._cfactor = self.raster_factory(raster, flag_mask=False)

        # checks on raw raster data
        valid_non_nan(self.cfactor.arr)
        valid_array_type(self.cfactor.arr, required_type=np.float32)
        lower, upper = 0, 1
        valid_boundaries(
            self.cfactor.arr[self.cfactor.arr != self.rp.nodata],
            lower=lower,
            upper=upper,
        )
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the cfactor raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.cfactor.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, vmin=lower, vmax=upper, *args, **kwargs
            )
            ax.set_title("C-factor [-]")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._cfactor.plot = plot
        self._cfactor.file_path = raster

    @property
    def buffers(self):
        """Return the buffers raster.

        For documentation, see :ref:`here <watemsedem:buffermap>`
        """
        if self._buffers is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "buffer map filename", str
            )
            self.buffers = raster
        return self._buffers

    @buffers.setter
    def buffers(self, raster):
        """Set the buffers raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._buffers = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self.buffers.arr)
        valid_array_type(self.buffers.arr, required_type=np.int16)
        valid_boundaries(self.buffers.arr, lower=0, upper=None)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        labels = ["No buffer", "Buffer"]

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the buffers raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.buffers.arr, self.mask.arr, self._nodata)
            # binary plotting: if larger than 0, it is a buffer id!
            arr[arr > 0] = 1  # binary plotting!
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, labels, *args, **kwargs
            )
            ax.set_title("Buffers")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._buffers.plot = plot
        self._buffers.file_path = raster

    @property
    def dtm(self):
        """Return the DTM raster.

        For documentation, see :ref:`here <watemsedem:dtmmap>`
        """
        if self._dtm is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "dtm filename", str
            )
            self.dtm = raster
        return self._dtm

    @dtm.setter
    def dtm(self, raster):
        """Set the DTM raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._dtm = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self.dtm.arr)
        valid_array_type(self.dtm.arr, required_type=np.float32)
        # crucial that code does NOT run when nodata values detected!
        valid_nodata(self.dtm.arr, nodata_value=self._nodata)
        valid_nodata(self.dtm.arr, nodata_value=self._nodata)
        valid_boundaries(self.dtm.arr, lower=-431, upper=9000)
        # +- lowest and highest points on earth
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the dtm raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.dtm.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, *args, **kwargs
            )
            ax.set_title("DTM [m MSL]")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._dtm.plot = plot
        self._dtm.file_path = raster

    @property
    def kfactor(self):
        """Return the K-factor raster.

        For documentation, see :ref:`here <watemsedem:kmap>`
        """
        if self._kfactor is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "k factor filename", str
            )
            self.kfactor = raster
        return self._kfactor

    @kfactor.setter
    def kfactor(self, raster):
        """Set the K-factor raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._kfactor = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self._kfactor.arr)
        # NO need for checking no data, deal with this in plotting!
        valid_array_type(self._kfactor.arr, required_type=np.int16)
        valid_boundaries(
            self._kfactor.arr[self._kfactor.arr != self._nodata], lower=0, upper=None
        )  # No data value excluded from check
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the kfactor raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.kfactor.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, *args, **kwargs
            )
            ax.set_title("K-factor [kg.h]/[MJ.mm]")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._kfactor.plot = plot
        self._kfactor.file_path = raster

    @property
    def ktc(self):
        """Return the kTC raster.

        For documentation, see :ref:`here <watemsedem:ktcmap>`
        """
        if self._ktc is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "ktc map filename", str
            )
            self.ktc = raster
        return self._ktc

    @ktc.setter
    def ktc(self, raster):
        """Set the kTC raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._ktc = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self.ktc.arr)
        valid_array_type(self.ktc.arr, required_type=np.float32)
        valid_boundaries(
            self.ktc.arr[(self.ktc.arr != 9999) & (self.ktc.arr != self._nodata)],
            lower=0,
            upper=20,
        )  # 0 to 20 if not nodata
        valid_values(self.ktc.arr[self._ktc.arr > 20], [9999])
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        label = ["9999"]

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the ktc raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.ktc.arr, self.mask.arr, self._nodata)
            arr_nodata = mask_array_with_val(arr, arr, 9999)
            fig, ax = plot_continuous_raster(
                fig, ax, arr_nodata, self.rp.bounds, *args, **kwargs
            )
            arr_only_nodata = np.ma.masked_where(arr != 9999, arr)
            fig, ax = plot_discrete_raster(
                fig, ax, arr_only_nodata, self.rp.bounds, label, "Set1"
            )
            ax.set_title("kTC [m]")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._ktc.plot = plot
        self._ktc.file_path = raster

    @property
    def outlet(self):
        """Return the outlet raster.

        For documentation, see :ref:`here <watemsedem:outletmap>`
        """
        if self._outlet is None:
            try:
                filename = get_item_from_ini(
                    self.ini, "Files", "outlet map filename", str
                )
            except (ValueError, FileNotFoundError):
                filename = None

            if filename is None:
                filename = "Outlet.rst"

            raster = self.modelinputfolder / filename
            self.outlet = raster

        return self._outlet

    @outlet.setter
    def outlet(self, raster):
        """Set the outlet raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._outlet = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self.outlet.arr)
        valid_nodata(self.outlet.arr)
        valid_array_type(self.outlet.arr, required_type=np.int16)
        valid_values(self.outlet.arr, unique_values=[0, 1])
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the outlet raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.outlet.arr, self.mask.arr, self._nodata)
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, ["no outlet", "outlet"], "Reds"
            )
            ax.set_title("Outlet (1) and non-outlet (0) cells")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._outlet.plot = plot
        self._outlet.file_path = raster

    @property
    def pfactor(self):
        """Return the P-factor raster.

        For documentation, see :ref:`here <watemsedem:pmap>`
        """
        if self._pfactor is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "p factor map filename", str
            )
            self.pfactor = raster
        return self._pfactor

    @pfactor.setter
    def pfactor(self, raster):
        """Set the P-factor raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._pfactor = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self.pfactor.arr[self.mask.arr == 1])
        valid_nodata(
            self.pfactor.arr[self.mask.arr == 1]
        )  # since only binary values of use!
        lower, upper = 0, 1
        valid_boundaries(self.pfactor.arr[self.mask.arr == 1], lower=lower, upper=upper)
        valid_array_type(self.pfactor.arr[self.mask.arr == 1], required_type=np.float32)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the pfactor raster.

             Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.pfactor.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, vmin=lower, vmax=upper, *args, **kwargs
            )
            ax.set_title("P-factor [-]")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._pfactor.plot = plot
        self._pfactor.file_path = raster

    @property
    def compositelanduse(self):
        """Return the compositelanduse raster.

        For documentation, see :ref:`here <watemsedem:prcmap>`
        """
        if self._compositelanduse is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "parcel filename", str
            )
            self.compositelanduse = raster
        return self._compositelanduse

    @compositelanduse.setter
    def compositelanduse(self, raster):
        """Set the compositelanduse raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._compositelanduse = self.raster_factory(raster, flag_mask=False)

        # checks
        valid_non_nan(self.compositelanduse.arr)
        valid_array_type(self.compositelanduse.arr, required_type=np.int16)
        valid_boundaries(self.compositelanduse.arr, lower=-32767, upper=32767)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(nodata=None, *args, **kwargs):
            """Plot the composite landuse raster with standardized colors.

            Parameters
            ----------
            nodata : int, optional
                Nodata value; matching cells are masked (set to ``NaN``) before
                plotting. When ``None`` no masking is applied.
            *args, **kwargs
                Additional arguments passed to
                :func:`pywatemsedem.io.plots.plot_landuse`.
            """
            plot_landuse(self._compositelanduse.arr, nodata, *args, **kwargs)

        self._compositelanduse.plot = plot
        self._compositelanduse.file_path = raster

    @property
    def ptef(self):
        """Return the PTEF raster.

        For documentation, see :ref:`here <watemsedem:parceltrapppingcrop>`
        """
        if self._ptef is None:
            filename = "PTEFmap.rst"
            raster = self.modelinputfolder / filename
            self.ptef = raster

        return self._ptef

    @ptef.setter
    def ptef(self, raster):
        """Set the PTEF raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._ptef = self.raster_factory(raster, flag_mask=False)
        # checks on raster data
        valid_non_nan(self.ptef.arr)
        valid_array_type(self.ptef.arr, required_type=np.int16)
        # int16, maar waarom niet float32?
        lower, upper = 0, 100
        valid_boundaries(self.ptef.arr, lower=lower, upper=upper)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the ptef raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes

            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.ptef.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, vmin=lower, vmax=upper, *args, **kwargs
            )
            ax.set_title("PTEF [%]")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._ptef.plot = plot
        self._ptef.file_path = raster

    @property
    def riversegments(self):
        """Return the riversegments raster.

        For documentation, see :ref:`here <watemsedem:riversegmentfile>`
        """
        if self._riversegments is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "river segment filename", str
            )
            self.riversegments = raster
        return self._riversegments

    @riversegments.setter
    def riversegments(self, raster):
        """Set the riversegments raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._riversegments = self.raster_factory(raster, flag_mask=False)

        # checks
        valid_non_nan(self.riversegments.arr)
        valid_array_type(self.riversegments.arr, required_type=np.int16)
        valid_boundaries(self.riversegments.arr, lower=0, upper=None)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the riversegments raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(
                self.riversegments.arr, self.mask.arr, self._nodata
            )
            arr_only_rivers = np.ma.masked_where(arr == 0, arr)
            fig, ax = plot_continuous_raster(
                fig, ax, arr_only_rivers, self.rp.bounds, *args, **kwargs
            )
            arr_only_norivers = np.ma.masked_where(arr != 0, arr)
            fig, ax = plot_continuous_raster(
                fig,
                ax,
                arr_only_norivers,
                self.rp.bounds,
                cmap="summer",
                colorbar=False,
                alpha=0.8,
            )
            ax.set_title("Riversegments")
            ax.set_facecolor("lightgray")

            return fig, ax

        self._riversegments.plot = plot
        self._riversegments.file_path = raster

    @property
    def riverrouting(self):
        """Return the riverrouting raster.

        For documentation, see :ref:`here <watemsedem:routingmap>`
        """
        if self._riverrouting is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "river routing filename", str
            )
            self.riverrouting = raster
        return self._riverrouting

    @riverrouting.setter
    def riverrouting(self, raster):
        """Set the riverrouting raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._riverrouting = self.raster_factory(raster, flag_mask=False)

        # checks
        valid_non_nan(self.riverrouting.arr)
        valid_array_type(self.riverrouting.arr, required_type=np.int16)
        valid_values(
            self.riverrouting.arr[self.riverrouting.arr != self._nodata],
            unique_values=np.arange(0, 9).tolist(),
        )
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)
        colormap_start = mpl.colormaps["tab10"]
        colorlist = []
        for i in range(0, 9):
            color = mpl.colors.rgb2hex(colormap_start(i))
            colorlist.append(color)
        colormap_routing = colors.ListedColormap(colorlist)
        labels = [
            "0 (no routing)",
            "1 (North)",
            "2 (NorthEast)",
            "3 (East)",
            "4 (SouthEast)",
            "5 (South)",
            "6 (SouthWest)",
            "7 (West)",
            "8 (NorthWest)",
        ]

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the riverrouting raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(
                self.riverrouting.arr, self.mask.arr, self._nodata
            )
            arr[arr == self._nodata] = 0  # no routing
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, labels, colormap_routing, *args, **kwargs
            )
            ax.set_title("Riverrouting")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._riverrouting.plot = plot
        self._riverrouting.file_path = raster

    @property
    def sewers(self):
        """Return the sewers raster.

        For documentation, see :ref:`here <watemsedem:sewermapfile>`
        """
        if self._sewers is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "Sewer map filename", str
            )
            self.sewers = raster
        return self._sewers

    @sewers.setter
    def sewers(self, raster):
        """Set the sewers raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._sewers = self.raster_factory(raster, flag_mask=False)

        # checks
        valid_non_nan(self.sewers.arr)
        valid_array_type(self.sewers.arr, required_type=np.float32)
        lower, upper = 0, 1
        valid_boundaries(self.sewers.arr, lower=lower, upper=upper)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the sewers raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.sewers.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, vmin=lower, vmax=upper, *args, **kwargs
            )
            ax.set_title("Fraction of sediment in sewers")
            ax.set_facecolor("lightgray")

            return fig, ax

        self._sewers.plot = plot
        self._sewers.file_path = raster

    @property
    def sewers_id(self):
        """Return the sewers id raster, None if it does not exist.

        The sewers id raster holds for every endpoint pixel (see
        :attr:`sewers`) the type of endpoint, as defined by the user in the
        ``type_id`` column of the endpoints vector of the scenario (see
        :attr:`pywatemsedem.scenario.Scenario.vct_endpoints`, e.g. 1: sewers,
        2: ditches), and zero elsewhere. It is not a WaTEM/SEDEM input file:
        pywatemsedem writes it next to the sewers raster in the model input
        folder (``sewers_id.rst``, see
        :class:`pywatemsedem.templates.InputFileName`). If the file does not
        exist, e.g. as the model input was not prepared with pywatemsedem or
        has no endpoints, None is returned.
        """
        if self._sewers_id is None:
            raster = self.modelinputfolder / InputFileName().endpoints_id_file
            if not raster.exists():
                return None
            self.sewers_id = raster
        return self._sewers_id

    @sewers_id.setter
    def sewers_id(self, raster):
        """Set the sewers id raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._sewers_id = self.raster_factory(raster, flag_mask=False)

        # checks: a non-negative integer type id per pixel
        arr = self.sewers_id.arr
        valid_non_nan(arr)
        valid = arr != self.rp.nodata
        if np.any(arr[valid] < 0) or np.any(arr[valid] != np.round(arr[valid])):
            msg = "The sewers id raster should hold non-negative integer type ids."
            raise ValueError(msg)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, title=None, *args, **kwargs):
            """Plot the sewers id raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis
            title: str, default = None
                Plot title, no title if not given.

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.sewers_id.arr, self.mask.arr, self._nodata)
            type_ids = np.unique(arr.compressed())
            labels = [
                "no endpoint" if type_id == 0 else f"type {int(type_id)}"
                for type_id in type_ids
            ]
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, labels, "tab10", *args, **kwargs
            )
            if title is not None:
                ax.set_title(title)
            ax.set_facecolor("lightgray")
            return fig, ax

        self._sewers_id.plot = plot
        self._sewers_id.file_path = raster

    @property
    def upstream_segments(self):
        """Return the upstream_segments table.

        For documentation, see :ref:`here <watemsedem:upstrsegments>`
        """
        if self._upstream_segments is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "upstream segments", str
            )
            self.upstream_segments = raster
        return self._upstream_segments

    @upstream_segments.setter
    def upstream_segments(self, text):
        """Set the upstream_segments table.

        Parameters
        ----------
        text: pathlib.Path | str
        """
        self._upstream_segments = pd.read_table(text)
        self._upstream_segments.file_path = text
        # checks
        array = self.upstream_segments[["line_id", "upstream_line"]].values
        valid_non_nan(array)
        valid_values(array, unique_values=np.unique(self.riversegments.arr).tolist())
        valid_array_type(array, required_type=np.int64)

    @property
    def adjacent_segments(self):
        """Return the adjacent_segments table.

        For documentation, see :ref:`here <watemsedem:adjsegments>`
        """
        if self._adjacent_segments is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "adjectant segments", str
            )
            self.adjacent_segments = raster
        return self._adjacent_segments

    @adjacent_segments.setter
    def adjacent_segments(self, text):
        """Set the adjacent_segments table.

        Parameters
        ----------
        text: pathlib.Path | str
        """

        self._adjacent_segments = pd.read_table(text)
        self._adjacent_segments.file_path = text
        # checks
        array = self.adjacent_segments.values
        valid_non_nan(array)
        valid_values(array, unique_values=np.unique(self.riversegments.arr).tolist())
        valid_array_type(array, required_type=np.int64)

    @property
    def ktil(self):
        """Return the ktil raster.

        For documentation, see :ref:`here <watemsedem:ktilmap>`"""
        if self._ktil is None:
            try:
                filename = get_item_from_ini(
                    self.ini, "Files", "ktil map filename", str
                )
            except (ValueError, FileNotFoundError):
                filename = None

            if filename is None:
                filename = "ktilmap.rst"

            raster = self.modelinputfolder / filename
            self.ktil = raster

        return self._ktil

    @ktil.setter
    def ktil(self, raster):
        """Set the ktil raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._ktil = self.raster_factory(raster, flag_mask=False)
        # checks
        valid_non_nan(self._ktil.arr)
        valid_array_type(self._ktil.arr, required_type=np.int16)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)
        self._ktil.file_path = raster

    @property
    def tillagedirection(self):
        """Return the tillagedirection raster.

        For documentation, see :ref:`here <watemsedem:tildirmap>`"""
        if self._tillagedirection is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "Tillage direction filename", str
            )
            self.tillagedirection = raster
        return self._tillagedirection

    @tillagedirection.setter
    def tillagedirection(self, raster):
        """Set the tillagedirection raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._tillagedirection = self.raster_factory(raster, flag_mask=False)

        valid_non_nan(self.tillagedirection.arr)
        valid_nodata(self.tillagedirection.arr)
        valid_array_type(self.tillagedirection.arr, required_type=np.float32)
        valid_boundaries(self.tillagedirection.arr, lower=0, upper=360)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the tillagedirection raster.

            Parameters
            ----------
            fig : matplotlib.figure.Figure, default None
                If not given, defaults to generating a new figure.
            ax : matplotlib.axes.Axes, default None
                If not given, defaults to generating a new axis.
            *args, **kwargs
                Additional arguments passed to
                :func:`pywatemsedem.io.plots.plot_continuous_raster`.

            Returns
            -------
            fig : matplotlib.figure.Figure
            ax : matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(
                self.tillagedirection.arr, self.mask.arr, self._nodata
            )
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, *args, **kwargs
            )
            ax.set_title("Tillage direction")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._tillagedirection.plot = plot
        self._tillagedirection.file_path = raster

    @property
    def orientedroughness(self):
        """Return the orientedroughness raster.

        For documentation, see :ref:`here <watemsedem:orientedroughnessmap>`
        """
        if self._orientedroughness is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "Oriented roughness filename", str
            )
            self.orientedroughness = raster
        return self._orientedroughness

    @orientedroughness.setter
    def orientedroughness(self, raster):
        """Set the orientedroughness raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._orientedroughness = self.raster_factory(raster, flag_mask=False)

        valid_non_nan(self.orientedroughness.arr)
        valid_nodata(self.orientedroughness.arr)
        valid_array_type(self.orientedroughness.arr, required_type=np.float32)
        valid_boundaries(self.orientedroughness.arr, lower=0, upper=None)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the orientedroughness raster.

            Parameters
            ----------
            fig : matplotlib.figure.Figure, default None
                If not given, defaults to generating a new figure.
            ax : matplotlib.axes.Axes, default None
                If not given, defaults to generating a new axis.
            *args, **kwargs
                Additional arguments passed to
                :func:`pywatemsedem.io.plots.plot_continuous_raster`.

            Returns
            -------
            fig : matplotlib.figure.Figure
            ax : matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(
                self.orientedroughness.arr, self.mask.arr, self._nodata
            )
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, *args, **kwargs
            )
            ax.set_title("Oriented roughness")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._orientedroughness.plot = plot
        self._orientedroughness.file_path = raster

    @property
    def ditches(self):
        """Return the ditches raster.

        For documentation, see :ref:`here <watemsedem:ditchmap>`
        """
        if self._ditches is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "Ditch map filename", str
            )
            self.ditches = raster
        return self._ditches

    @ditches.setter
    def ditches(self, raster):
        """Set the ditches raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._ditches = self.raster_factory(raster, flag_mask=False)

        valid_non_nan(self.ditches.arr)
        valid_nodata(self.ditches.arr)
        valid_values(
            self.ditches.arr[self.ditches.arr != self._nodata],
            unique_values=np.arange(0, 9).tolist(),
        )
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)
        colormap_start = mpl.colormaps["tab10"]
        colorlist = []
        for i in range(0, 9):
            color = mpl.colors.rgb2hex(colormap_start(i))
            colorlist.append(color)
        colormap_routing = colors.ListedColormap(colorlist)
        labels = [
            "0 (no routing)",
            "1 (North)",
            "2 (NorthEast)",
            "3 (East)",
            "4 (SouthEast)",
            "5 (South)",
            "6 (SouthWest)",
            "7 (West)",
            "8 (NorthWest)",
        ]

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the ditches raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.ditches.arr, self.mask.arr, self._nodata)
            arr[arr == self._nodata] = 0  # no routing
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, labels, colormap_routing, *args, **kwargs
            )
            ax.set_title("Ditches")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._ditches.plot = plot
        self._ditches.file_path = raster

    @property
    def dams(self):
        """Return the dams raster.

        For documentation, see :ref:`here <watemsedem:dammap>`
        """
        if self._dams is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "Dam map filename", str
            )
            self.dams = raster
        return self._dams

    @dams.setter
    def dams(self, raster):
        """Set the dams raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._dams = self.raster_factory(raster, flag_mask=False)

        valid_non_nan(self.dams.arr)
        valid_nodata(self.dams.arr)
        valid_values(
            self.dams.arr[self.dams.arr != self._nodata],
            unique_values=np.arange(0, 9).tolist(),
        )
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)
        colormap_start = mpl.colormaps["tab10"]
        colorlist = []
        for i in range(0, 9):
            color = mpl.colors.rgb2hex(colormap_start(i))
            colorlist.append(color)
        colormap_routing = colors.ListedColormap(colorlist)
        labels = [
            "0 (no routing)",
            "1 (North)",
            "2 (NorthEast)",
            "3 (East)",
            "4 (SouthEast)",
            "5 (South)",
            "6 (SouthWest)",
            "7 (West)",
            "8 (NorthWest)",
        ]

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the dams raster.

            Parameters
            ----------
            fig: matplotlib.figure.Figure, default = None
                if not given, defaults to generating new figure
            ax: matplotlib.pyplot.axis, default = None
                if not given, defaults to generating new axis

            Returns
            -------
            fig: matplotlib.figure.Figure

            ax: matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.dams.arr, self.mask.arr, self._nodata)
            arr[arr == self._nodata] = 0  # no routing
            fig, ax = plot_discrete_raster(
                fig, ax, arr, self.rp.bounds, labels, colormap_routing, *args, **kwargs
            )
            ax.set_title("Dams")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._dams.plot = plot
        self._dams.file_path = raster

    @property
    def cn(self):
        """Return the CN raster.

        For documentation, see :ref:`here <watemsedem:cnmap>`
        """
        if self._cn is None:
            raster = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "CN map filename", str
            )
            self.cn = raster
        return self._cn

    @cn.setter
    def cn(self, raster):
        """Set the CN raster.

        Parameters
        ----------
        raster: pathlib.Path | str
        """
        self._cn = self.raster_factory(raster, flag_mask=False)

        valid_non_nan(self.cn.arr)
        valid_nodata(self.cn.arr)
        valid_array_type(self.cn.arr, required_type=np.float32)
        valid_boundaries(self.orientedroughness.arr, lower=0, upper=100)
        check_raster_properties_raster_with_template(self.rp, raster, epsg=self.rp.epsg)

        def plot(fig=None, ax=None, *args, **kwargs):
            """Plot the CN raster.

            Parameters
            ----------
            fig : matplotlib.figure.Figure, default None
                If not given, defaults to generating a new figure.
            ax : matplotlib.axes.Axes, default None
                If not given, defaults to generating a new axis.
            *args, **kwargs
                Additional arguments passed to
                :func:`pywatemsedem.io.plots.plot_continuous_raster`.

            Returns
            -------
            fig : matplotlib.figure.Figure
            ax : matplotlib.axes.Axes
            """
            fig, ax = axes_creator(fig, ax)
            arr = mask_array_with_val(self.cn.arr, self.mask.arr, self._nodata)
            fig, ax = plot_continuous_raster(
                fig, ax, arr, self.rp.bounds, *args, **kwargs
            )
            ax.set_title("Curve Number (CN)")
            ax.set_facecolor("lightgray")
            return fig, ax

        self._cn.plot = plot
        self._cn.file_path = raster

    @property
    def rainfall(self):
        """Return the rainfall table.

        For documentation, see :ref:`here <watemsedem:rainfallfile>`
        """
        if self._rainfall is None:
            text = self.modelinputfolder / get_item_from_ini(
                self.ini, "Files", "Rainfall filename", str
            )
            self.rainfall = text
        return self._rainfall

    @rainfall.setter
    def rainfall(self, text):
        """Set the rainfall table.

        Parameters
        ----------
        text: pathlib.Path | str
        """
        self._rainfall = pd.read_csv(text, sep="\t")

        if self._rainfall.shape[1] == 1:
            self._rainfall = pd.read_csv(text, sep=" ")

            if self._rainfall.shape[1] == 1:
                raise ValueError(
                    f"Rainfall file '{text}' could not be parsed correctly. "
                    "Expected 2 columns but only one column was detected "
                    "with both tab and space delimiters."
                )

        self._rainfall.file_path = text

        # checks
        array = self.rainfall.values
        valid_non_nan(array)
        valid_non_nan(array)
        valid_boundaries(self.rainfall.arr, lower=0, upper=100)
        valid_array_type(array, required_type=np.float32)
