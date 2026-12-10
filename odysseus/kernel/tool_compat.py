"""Cross-provider JSON schema sanitization and conservative Decimal/type-safe argument coercion."""
from __future__ import annotations

import copy
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any

_VALID_KEY_RE = re.compile(r"^[a-zA-Z0-9_.-]{1,64}$")


def _clean_key(key: str, used: set[str]) -> str:
    if _VALID_KEY_RE.fullmatch(key):
        used.add(key)
        return key
    base = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(key or "arg"))[:56].strip("_.") or "arg"
    cand = base
    n = 2
    while cand in used:
        suffix = f"_{n}"
        cand = base[: 64 - len(suffix)] + suffix
        n += 1
    used.add(cand)
    return cand


def _sanitize_node(node: Any, rename_map: dict[str, str], top_level: bool = False) -> Any:
    if not isinstance(node, dict):
        return node
    out = dict(node)

    # $ref must not carry sibling default/description keys on strict APIs
    if "$ref" in out and len(out) > 1:
        out = {"$ref": out["$ref"]}
        return out

    # Strip top-level oneOf/anyOf/allOf combinators that Anthropic/OpenAI reject on root params
    if top_level:
        for comb in ("oneOf", "anyOf", "allOf"):
            if comb in out and "type" not in out:
                out.pop(comb, None)
        out.setdefault("type", "object")

    # Normalize type: [X, "null"] or multi-type arrays
    tval = out.get("type")
    if isinstance(tval, list):
        non_null = [t for t in tval if t != "null"]
        has_null = "null" in tval
        if len(non_null) == 1:
            out["type"] = non_null[0]
            if has_null:
                out["nullable"] = True
        elif non_null:
            out.pop("type", None)
            out["anyOf"] = [{"type": t} for t in non_null]
            if has_null:
                out["nullable"] = True

    # Collapse nullable anyOf / oneOf and const unions -> enum
    for comb in ("anyOf", "oneOf"):
        variants = out.get(comb)
        if isinstance(variants, list):
            non_null_v = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
            has_null_v = len(non_null_v) < len(variants)
            if len(non_null_v) == 1 and isinstance(non_null_v[0], dict):
                merged = dict(non_null_v[0])
                for k, v in out.items():
                    if k not in (comb,) and k not in merged:
                        merged[k] = v
                if has_null_v:
                    merged["nullable"] = True
                out = _sanitize_node(merged, rename_map, top_level=top_level)
                break
            if non_null_v and all(isinstance(v, dict) and "const" in v for v in non_null_v):
                vals = [v["const"] for v in non_null_v]
                out.pop(comb, None)
                out["enum"] = vals
                if has_null_v:
                    out["nullable"] = True
                if "type" not in out and vals:
                    if all(isinstance(v, str) for v in vals):
                        out["type"] = "string"
                    elif all(isinstance(v, int) and not isinstance(v, bool) for v in vals):
                        out["type"] = "integer"

    # Recurse into properties, items, and $defs/definitions
    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties")
        if isinstance(props, dict):
            new_props: dict[str, Any] = {}
            used_keys: set[str] = set()
            local_map: dict[str, str] = {}
            for k, v in props.items():
                sk = _clean_key(str(k), used_keys)
                if sk != str(k):
                    rename_map[sk] = str(k)
                    local_map[str(k)] = sk
                new_props[sk] = _sanitize_node(v, rename_map, top_level=False)
            out["properties"] = new_props
            if isinstance(out.get("required"), list):
                out["required"] = [local_map.get(str(r), str(r)) for r in out["required"]]
        elif top_level:
            out["properties"] = {}

    if "items" in out:
        out["items"] = _sanitize_node(out["items"], rename_map, top_level=False)

    for def_key in ("$defs", "definitions"):
        defs = out.get(def_key)
        if isinstance(defs, dict):
            out[def_key] = {k: _sanitize_node(v, rename_map, top_level=False) for k, v in defs.items()}

    return out


def sanitize_tool_schemas(
    schemas: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """Normalize tool JSON schemas across providers; return `(sanitized, {tool_name: {safe_key: orig_key}})`."""
    out: list[dict[str, Any]] = []
    renames: dict[str, dict[str, str]] = {}
    for item in schemas:
        if not isinstance(item, dict):
            continue
        cloned = copy.deepcopy(item)
        name = str(cloned.get("name") or "")
        raw_schema = cloned.get("schema")
        if isinstance(raw_schema, dict):
            rmap: dict[str, str] = {}
            cloned["schema"] = _sanitize_node(raw_schema, rmap, top_level=True)
            if rmap and name:
                renames[name] = rmap
        out.append(cloned)
    return out, renames


def _coerce_value(val: Any, spec: dict[str, Any]) -> Any:
    if not isinstance(spec, dict):
        return val
    if val == "null" and spec.get("nullable"):
        return None
    if val is None:
        return None

    expected = spec.get("type")
    if isinstance(expected, list):
        non_null = [t for t in expected if t != "null"]
        expected = non_null[0] if len(non_null) == 1 else None

    if expected == "integer" and isinstance(val, str):
        s = val.strip()
        if re.fullmatch(r"[+-]?\d+", s):
            try:
                return int(s)
            except ValueError:
                return val
    elif expected == "number" and isinstance(val, str):
        s = val.strip()
        try:
            d = Decimal(s)
            if d.is_finite():
                return int(d) if d == int(d) and "." not in s and "e" not in s.lower() else float(d)
        except (InvalidOperation, ValueError):
            return val
    elif expected == "boolean" and isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    elif expected == "array":
        parsed = val
        if isinstance(val, str):
            s = val.strip()
            if s.startswith("["):
                try:
                    loaded = json.loads(s)
                    if isinstance(loaded, list):
                        parsed = loaded
                except ValueError:
                    pass
            elif s:
                parsed = [val]
        if isinstance(parsed, list) and isinstance(spec.get("items"), dict):
            item_spec = spec["items"]
            return [_coerce_value(el, item_spec) for el in parsed]
        return parsed
    elif expected == "object":
        parsed_obj = val
        if isinstance(val, str):
            s = val.strip()
            if s.startswith("{"):
                try:
                    loaded = json.loads(s)
                    if isinstance(loaded, dict):
                        parsed_obj = loaded
                except ValueError:
                    return val
        if isinstance(parsed_obj, dict) and isinstance(spec.get("properties"), dict):
            props = spec["properties"]
            return {
                k: (_coerce_value(v, props[k]) if k in props else v)
                for k, v in parsed_obj.items()
            }
        return parsed_obj
    return val


def coerce_tool_args(
    schema: dict[str, Any] | None,
    args: dict[str, Any] | Any,
    rename_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Conservatively coerce scalar/JSON-encoded args against `schema`, then restore original property names."""
    if not isinstance(args, dict):
        return {}
    props = schema.get("properties") if isinstance(schema, dict) else None
    coerced: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(props, dict) and k in props and isinstance(props[k], dict):
            coerced[k] = _coerce_value(v, props[k])
        else:
            coerced[k] = v
    if not rename_map:
        return coerced
    return {(rename_map[k] if k in rename_map else k): v for k, v in coerced.items()}
