"""SQLite-backed document store, namespaced per tenant and module.

State is JSON-encoded with a small codec that understands dataclasses, enums
and dates, so modules can keep using their existing dataclasses as documents.
The decoded dict is cached in memory and returned by reference: mutate it and
call ``save`` to persist.
"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3
from dataclasses import fields, is_dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from threading import RLock
from typing import Any, Callable

DEFAULT_TENANT = "demo"


def _db_path() -> Path:
    configured = os.getenv("VAFA_DB_PATH")
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parent.parent / "var" / "vafa.db"


def encode(value: Any) -> Any:
    if isinstance(value, Enum):
        return {"__enum__": f"{type(value).__module__}.{type(value).__qualname__}", "value": value.value}
    if isinstance(value, datetime):
        return {"__datetime__": value.isoformat()}
    if isinstance(value, date):
        return {"__date__": value.isoformat()}
    if is_dataclass(value) and not isinstance(value, type):
        return {
            "__dc__": f"{type(value).__module__}.{type(value).__qualname__}",
            "fields": {item.name: encode(getattr(value, item.name)) for item in fields(value)},
        }
    if hasattr(value, "model_dump") and hasattr(type(value), "model_validate"):
        return {
            "__model__": f"{type(value).__module__}.{type(value).__qualname__}",
            "fields": encode(value.model_dump()),
        }
    if isinstance(value, dict):
        return {str(key): encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode(item) for item in value]
    if isinstance(value, set):
        return {"__set__": sorted(encode(item) for item in value)}
    return value


def _resolve(name: str) -> Any:
    module_name, _, qualname = name.rpartition(".")
    if not module_name:
        raise ValueError(f"unqualified type name: {name}")
    module = importlib.import_module(module_name)
    target = module
    for part in qualname.split("."):
        target = getattr(target, part)
    return target


def decode(value: Any) -> Any:
    if isinstance(value, list):
        return [decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "__enum__" in value:
        return _resolve(value["__enum__"])(value["value"])
    if "__date__" in value:
        return date.fromisoformat(value["__date__"])
    if "__datetime__" in value:
        return datetime.fromisoformat(value["__datetime__"])
    if "__set__" in value:
        return {decode(item) for item in value["__set__"]}
    if "__dc__" in value:
        cls = _resolve(value["__dc__"])
        return cls(**{key: decode(item) for key, item in value["fields"].items()})
    if "__model__" in value:
        return _resolve(value["__model__"]).model_validate(decode(value["fields"]))
    return {key: decode(item) for key, item in value.items()}


class Store:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or _db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._cache: dict[tuple[str, str], dict] = {}
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS documents ("
            " tenant TEXT NOT NULL,"
            " module TEXT NOT NULL,"
            " payload TEXT NOT NULL,"
            " updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " PRIMARY KEY (tenant, module))"
        )
        self._conn.commit()

    def load(self, tenant: str, module: str, default: Callable[[], dict]) -> dict:
        key = (tenant, module)
        with self._lock:
            if key in self._cache:
                return self._cache[key]
            row = self._conn.execute(
                "SELECT payload FROM documents WHERE tenant = ? AND module = ?", (tenant, module)
            ).fetchone()
            data = decode(json.loads(row[0])) if row else default()
            self._cache[key] = data
            return data

    def save(self, tenant: str, module: str, data: dict) -> None:
        payload = json.dumps(encode(data), ensure_ascii=False)
        with self._lock:
            self._cache[(tenant, module)] = data
            self._conn.execute(
                "INSERT INTO documents (tenant, module, payload, updated_at)"
                " VALUES (?, ?, ?, CURRENT_TIMESTAMP)"
                " ON CONFLICT(tenant, module) DO UPDATE SET"
                " payload = excluded.payload, updated_at = CURRENT_TIMESTAMP",
                (tenant, module, payload),
            )
            self._conn.commit()

    def clear(self, tenant: str, module: str | None = None) -> None:
        with self._lock:
            if module is None:
                for key in [key for key in self._cache if key[0] == tenant]:
                    self._cache.pop(key, None)
                self._conn.execute("DELETE FROM documents WHERE tenant = ?", (tenant,))
            else:
                self._cache.pop((tenant, module), None)
                self._conn.execute(
                    "DELETE FROM documents WHERE tenant = ? AND module = ?", (tenant, module)
                )
            self._conn.commit()

    def tenants(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT tenant FROM documents ORDER BY tenant").fetchall()
        return [row[0] for row in rows]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            self._cache.clear()


store = Store()
