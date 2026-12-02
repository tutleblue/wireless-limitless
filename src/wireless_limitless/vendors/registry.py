"""Ordered list of vendor plugins (first match wins)."""

from __future__ import annotations

from ..storage import Storage
from .base import VendorPlugin
from .qcy import QcyPlugin


def all_plugins(storage: Storage) -> list[VendorPlugin]:
    plugins: list[VendorPlugin] = [QcyPlugin(storage)]
    return plugins
