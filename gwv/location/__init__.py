# Copyright (c) 2026, Gregory A. Johnson
# SPDX-License-Identifier: BSD-3-Clause

"""
location/ — Pluggable event location registry.

Usage:
  from gwv.location import all_locators, get_locator, register
  from gwv.location.base import LocatorBase, LocationResult

To add a custom locator:
  1. Subclass LocatorBase, implement locate()
  2. Call register(MyLocator())
"""

from .base import LocatorBase, LocationResult
from .geiger import GeigerLocator

_registry: list[LocatorBase] = [
    GeigerLocator(),
]


def register(locator: LocatorBase):
    """Register a custom locator plugin at highest priority."""
    _registry.insert(0, locator)


def all_locators() -> list[LocatorBase]:
    return list(_registry)


def get_locator(name: str) -> LocatorBase | None:
    for loc in _registry:
        if loc.name == name:
            return loc
    return None
