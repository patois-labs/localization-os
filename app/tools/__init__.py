"""The Localization OS tool registry (agent tools phase 1).

Standard library only, on purpose: the MCP server (integrations/mcp-server/server.py)
imports this package without importing the app, and the parity guards read the
generated manifest.json without importing anything at all.

Documented in: docs/architecture/tools.md
"""
