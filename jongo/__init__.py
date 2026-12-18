# Jongo — a full-stack Python web framework.
# Copyright (C) 2026 Joshua Harty
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU Affero General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option) any
# later version. It is distributed WITHOUT ANY WARRANTY; without even the implied
# warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU
# Affero General Public License (the LICENSE file, or <https://www.gnu.org/licenses/>)
# for the full terms.
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Jongo: a full-stack Python web framework.

Pages, server code and reactive UI in one language. Components are plain Python
that renders on the server and compiles to JavaScript for the browser.
"""
# Set before the imports below: jongo._accel compares it with the accelerator's version.
__version__ = "0.9.0"

from .app import Jongo, Page
from .diagnostics import doctor
from .errors import CompileError, Forbidden, HTTPError, JongoError, NotFound, ServerError, explain
from .http import Request, Response, is_local_url, json_response, redirect
from .introspect import context, describe
from .live import broadcast
from .monitor import status
from .rpc import server
from .schema import json_schema, openapi
from .styles import css, global_css
from .toolserver import ToolServer
from . import guard  # noqa: E402,F401 - jongo.guard: the capability helpers
from .vdom import (
    VNode,
    component,
    effect,
    form_values,
    fragment,
    h,
    js,
    live,
    navigate,
    raw,
    ref,
    refresh,
    state,
)


__all__ = [
    "Jongo", "Page", "Request", "Response", "redirect", "json_response", "is_local_url",
    "component", "state", "effect", "live", "ref", "navigate", "refresh", "form_values", "js",
    "broadcast", "describe", "context", "doctor", "status", "explain", "openapi", "json_schema",
    "server", "css", "global_css", "h", "raw", "fragment", "VNode",
    "HTTPError", "NotFound", "Forbidden", "ServerError", "CompileError", "JongoError", "ToolServer", "guard",
]

from . import _accel  # noqa: E402 - pick the accelerator once everything it checks against is loaded

_accel.select()
