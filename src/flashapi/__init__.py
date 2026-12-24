"""FlashAPI - Define your models. FlashAPI does the rest."""

from flashapi.core.custom_routes import CustomRoute, RouteBody, RouteParam, api_doc
from flashapi.core.operations import FlashAPIError, FlashOperations
from flashapi.core.schema import Model
from flashapi.features.auth import AuthBackend
from flashapi.features.mcp import MCP

__version__ = "0.1.0"
__all__ = [
    "MCP", "AuthBackend", "CustomRoute", "FlashAPIError", "FlashOperations", "Model", "RouteBody", "RouteParam", "api_doc",
]
