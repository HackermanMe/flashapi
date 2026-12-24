"""FlashAPI - Define your models. FlashAPI does the rest."""

from importlib.metadata import PackageNotFoundError, version

from flashapi.core.custom_routes import CustomRoute, RouteBody, RouteParam, api_doc
from flashapi.core.hooks import Change, Hooks
from flashapi.core.operations import FlashAPIError, FlashOperations
from flashapi.core.schema import Model
from flashapi.features.auth import AuthBackend
from flashapi.features.mcp import MCP

try:
    __version__ = version("python-flashapi")
except PackageNotFoundError:  # run from the sources, not installed
    __version__ = "0.0.0"
__all__ = [
    "MCP", "AuthBackend", "Change", "CustomRoute", "FlashAPIError", "FlashOperations", "Hooks", "Model", "RouteBody",
    "RouteParam", "api_doc",
]
