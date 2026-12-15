"""Unified Key-Value State Store with transparent one-time migration from legacy JSON files."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .db import UnifiedDB


class UnifiedStateStore:
    """Crash-safe namespaced JSON state wrapper backed by `UnifiedDB.kv_state`."""

    def __init__(self, db: UnifiedDB, tenant_id: str):
        self._db = db
        self._tid = str(tenant_id)

    def get(self, namespace: str, key: str, default: Any = None) -> Any:
        return self._db.kv_get(self._tid, namespace, key, default=default)

    def set(self, namespace: str, key: str, value: Any) -> None:
        self._db.kv_set(self._tid, namespace, key, value)

    def delete(self, namespace: str, key: str) -> bool:
        return self._db.kv_delete(self._tid, namespace, key)

    def list_namespace(self, namespace: str) -> dict[str, Any]:
        return self._db.kv_list(self._tid, namespace)

    def migrate_json_file(self, path: Path, namespace: str, key: str, default: Any = None) -> Any:
        """Load state from `kv_state`, importing once from a legacy JSON file if not yet migrated."""
        SENTINEL = object()
        existing = self._db.kv_get(self._tid, namespace, key, default=SENTINEL)
        if existing is not SENTINEL:
            return existing
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                self._db.kv_set(self._tid, namespace, key, loaded)
                return loaded
            except (OSError, ValueError):
                pass
        return default
