"""Backward-compatible exports for the migration API blueprint.

The implementation lives in :mod:`routes.migrations` so that route logic has
one source of truth.
"""

from routes.migrations import (
    delete_migration,
    list_migrations,
    locate_by_sn,
    mig_bp,
    reverse_lookup,
)

__all__ = [
    "delete_migration",
    "list_migrations",
    "locate_by_sn",
    "mig_bp",
    "reverse_lookup",
]
