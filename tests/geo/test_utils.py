import subprocess
import sys
from pathlib import Path

import geopandas as gpd
import pytest
from conftest import geodata
from shapely.geometry import Polygon

from pywatemsedem.defaults import SAGA_FLAGS
from pywatemsedem.geo.utils import (
    any_equal_element_in_vector,
    create_filename,
    execute_subprocess,
)


@pytest.mark.skip(reason="Unvalidated")
class TestExecuteSubprocess:
    """Test execute subprocess"""

    def test_execute_subprocess(self, tmp_path):
        """Test execute subprocess

        Parameters
        ----------
        tmp_path
        """

        # input
        vct_out = tmp_path / "test.shp"

        # test if a 'random' command line runs
        cmd_args = [
            "saga_cmd",
            SAGA_FLAGS,
            "shapes_grid",
            "6",
            "-GRID",
            str(geodata.rst_mask),
        ]
        cmd_args += ["-POLYGONS", str(vct_out), "-CLASS_ALL", "1", "-SPLIT", "0"]
        assert execute_subprocess(cmd_args)

    def test_execute_subprocess_error(self, tmp_path):
        """Test execute subprocess errors

        Parameters
        ----------
        tmp_path
        """
        # input
        vct_out = tmp_path / "test.shp"

        # catch error: in this case, command file because module not found
        cmd_args = [
            "saga_cmd",
            SAGA_FLAGS,
            "shapes_gridzzzz",
            "6",
            "-GRID",
            str(geodata.rst_mask),
        ]
        cmd_args += ["-POLYGONS", str(vct_out), "-CLASS_ALL", "1", "-SPLIT", "0"]
        with pytest.raises(OSError, match="Error: select a library"):
            execute_subprocess(cmd_args)


class TestAnyEqualVector:
    """Test if any element in vector is equal"""

    s1 = gpd.GeoSeries(
        [Polygon([(0, 0), (2, 2), (0, 2)]), Polygon([(0, 0), (1, 2), (0, 2)])]
    )

    s2 = gpd.GeoSeries(
        [Polygon([(0, 0), (2, 2), (0, 2)]), Polygon([(0, 0), (1, 2), (0, 3)])]
    )

    s3 = gpd.GeoSeries(
        [Polygon([(0, 0), (2, 2), (0, 3)]), Polygon([(0, 0), (1, 2), (0, 3)])]
    )

    def test_any_equal_element_in_vector(self):
        """Check if any element in the left series is equal to the right element"""
        assert any_equal_element_in_vector(self.s1, self.s2) is True
        assert any_equal_element_in_vector(self.s1, self.s3) is False


class TestCreateFilename:
    """Test the creation of temporary filenames"""

    def test_working_directory_untouched(self, tmp_path, monkeypatch):
        """Check that nothing is created in the current working directory"""
        monkeypatch.chdir(tmp_path)
        fname = create_filename(".tif")

        assert list(tmp_path.iterdir()) == []
        assert fname.is_absolute()
        assert fname.suffix == ".tif"
        assert fname.parent.is_dir()
        assert not fname.exists()
        # the same directory is used within one session
        assert create_filename(".shp").parent == fname.parent

    def test_custom_directory(self, tmp_path):
        """Check that a directory defined by the user is created and used"""
        directory = tmp_path / "custom"
        assert create_filename(".tif", directory).parent == directory
        assert directory.is_dir()

    def test_directory_removed_at_exit(self, tmp_path):
        """Check that the temporary directory is removed when Python exits"""
        code = (
            "from pywatemsedem.geo.utils import create_filename\n"
            "fname = create_filename('.txt')\n"
            "fname.touch()\n"
            "print(fname.parent)"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            check=True,
            cwd=tmp_path,
            text=True,
        )
        directory = Path(result.stdout.strip())
        assert directory.name.startswith("pywatemsedem_")
        assert not directory.exists()
        assert list(tmp_path.iterdir()) == []
