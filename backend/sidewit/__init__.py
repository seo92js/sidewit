"""Apply the SQL log privacy boundary for API, CLI and library entry points."""

from importlib.metadata import version

from sidewit.security import protect_sql_logs

# pyproject.toml is the only place the backend version is written.
__version__ = version("sidewit")

protect_sql_logs()
