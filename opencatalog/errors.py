"""Errors. Messages are shown to the operator: keep them short, with no tracebacks,
tokens or absolute paths outside the plugin data dir (security req O1)."""


class OpenCatalogError(Exception):
    """Base for every error the service reports to the page."""


class CatalogueError(OpenCatalogError):
    """The catalogue could not be fetched or is not a valid schema-2 catalogue."""


class DownloadError(OpenCatalogError):
    """A download failed: network, size cap, deadline, redirect or checksum."""


class WheelError(OpenCatalogError):
    """The wheel's archive or its openhop-plugin.json failed a check."""


class ManagerError(OpenCatalogError):
    """openHop's plugin manager is unreachable or answered with an error."""


class ReleaseError(OpenCatalogError):
    """openCatalog's own GitHub releases could not be read or have no usable release."""
