"""Where installed packages live, so Jongo never writes there (0.9.0).

An app imported from an installed package (``site-packages/acme_tools/server.py``) has its
``root`` inside site-packages. Nothing may be written there: not ``.jongo/secret``, not an MCP
client's configuration. A file written there is shared by every user of the environment,
removed by the next upgrade, and in a system Python can be read by other local users.
"""
from __future__ import annotations

import os
import site
import sysconfig
from pathlib import Path

__all__ = ["site_packages", "inside_site_packages"]


def site_packages() -> list[Path]:
    """Every directory installed packages are imported from in this Python, resolved."""
    found: list[Path] = []
    paths = sysconfig.get_paths()
    candidates = [paths.get("purelib"), paths.get("platlib")]
    try:
        candidates += list(site.getsitepackages())
    except AttributeError:  # some embedded Pythons have no site.getsitepackages
        pass
    try:
        candidates.append(site.getusersitepackages())
    except AttributeError:
        pass
    for candidate in candidates:
        if not candidate:
            continue
        try:
            resolved = Path(candidate).resolve()
        except OSError:
            continue
        if resolved not in found:
            found.append(resolved)
    return found


def inside_site_packages(path) -> bool:
    """Whether ``path`` is one of :func:`site_packages` or inside one."""
    try:
        target = Path(os.path.abspath(path)).resolve()
    except (OSError, ValueError):
        return False
    for base in site_packages():
        if target == base or base in target.parents:
            return True
    return False
