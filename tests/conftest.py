"""Load pyarrow before anything imports GDAL.

The GDAL bindings link the system GDAL, which carries its own Arrow C++ runtime;
the pyarrow wheel bundles another. Whichever loads second breaks DuckDB's Arrow scans
when GDAL came first ("mutex lock failed: Invalid argument"), and pyarrow first is
fine. No command loads both (the DuckDB exporters run without osgeo), but one pytest
process runs the GDAL reader tests and the exporter tests together.
"""

try:
    import pyarrow  # noqa: F401
except ModuleNotFoundError:  # the exporter tests skip without it
    pass
