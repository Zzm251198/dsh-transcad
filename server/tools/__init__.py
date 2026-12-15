"""Register all 54 domain MCP tools into `server.registry.DEFAULT_REGISTRY`."""
from __future__ import annotations

from server.tools import cartography, map_layers, matrix, modeling, plan, session

__all__ = ["plan", "session", "map_layers", "matrix", "modeling", "cartography"]
