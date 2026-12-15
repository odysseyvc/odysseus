"""Zero-dependency fast JSON shim using `orjson` when available, with stdlib `json` fallback."""
from __future__ import annotations

import json
from typing import Any

try:
    import orjson as _orjson  # type: ignore[import-not-found]
    HAS_ORJSON = True
except ImportError:  # pragma: no cover - tested via fallback assertions
    _orjson = None  # type: ignore[assignment]
    HAS_ORJSON = False


def loads(raw: str | bytes | bytearray) -> Any:
    """Parse JSON from str or bytes using orjson when installed, else stdlib json."""
    if HAS_ORJSON and _orjson is not None:
        try:
            return _orjson.loads(raw)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
    if isinstance(raw, (bytes, bytearray)):
        return json.loads(raw.decode("utf-8"))
    return json.loads(raw)


def dumps(obj: Any, *, sort_keys: bool = False, default: Any = None) -> str:
    """Serialize to a UTF-8 JSON str using orjson when available, with stdlib fallback."""
    if HAS_ORJSON and _orjson is not None:
        option = _orjson.OPT_SORT_KEYS if sort_keys else 0
        try:
            kwargs: dict[str, Any] = {"option": option} if option else {}
            if default is not None:
                kwargs["default"] = default
            return _orjson.dumps(obj, **kwargs).decode("utf-8")
        except TypeError:
            pass
    return json.dumps(obj, ensure_ascii=False, sort_keys=sort_keys, default=default)
