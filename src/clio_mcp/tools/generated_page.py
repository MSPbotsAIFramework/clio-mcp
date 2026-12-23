"""Rules for the generated tools: pages stay at 50 rows, a cut answer says how to read on, and steering
parameters (fields, order) may not name a field that is withheld from the answers."""
import json
import re
from urllib.parse import parse_qs, urlparse

from .generated import DROP_PATTERN, error_envelope, render

MAX_PAGE = 50
_STEERING = frozenset(("fields", "order"))
_TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9_]+")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _names_withheld(text) -> str | None:
    """The first identifier in a free-form value that the answers withhold, or None."""
    for word in _TOKEN_SPLIT.split(str(text)):
        for cand in {word, _CAMEL.sub("_", word)}:
            if cand and DROP_PATTERN.search(cand.lower()):
                return word
    return None


async def guard(op, kw, client):
    """Refuse a page size above the limit, or fields/order naming withheld data, before anything is sent."""
    names = {p["py"] for p in op["params"]}
    size = kw.get("limit")
    if isinstance(size, int) and not isinstance(size, bool) and (size > MAX_PAGE or size < 1):
        return error_envelope("invalid_argument", f"limit must be between 1 and {MAX_PAGE}; read the next page with page_token.")
    for p in op["params"]:
        if p["wire"] in _STEERING and kw.get(p["py"]) is not None:
            hit = _names_withheld(kw[p["py"]])
            if hit:
                return error_envelope("invalid_argument", f"{p['wire']} may not name '{hit}': that field is not available through this tool.")
    if "limit" in names and kw.get("limit") is None and hasattr(client, "default_limit"):
        client.default_limit = MAX_PAGE
    return None


def _next_token(data):
    """page_token of meta.paging.next in the raw reply (the URL itself is withheld from the answer)."""
    meta = data.get("meta") if isinstance(data, dict) else None
    paging = meta.get("paging") if isinstance(meta, dict) else None
    nxt = paging.get("next") if isinstance(paging, dict) else None
    if isinstance(nxt, str) and nxt:
        q = parse_qs(urlparse(nxt).query).get("page_token")
        return q[0] if q else None
    return None


def _cuts(node, top=True):
    """(rows cut in the main list, rows cut in a nested list) found by _truncated markers."""
    main = nested = False
    if isinstance(node, list):
        if any(isinstance(x, dict) and "_truncated" in x for x in node):
            main, nested = top, not top
        for x in node:
            m, n = _cuts(x, False)
            nested = nested or m or n
    elif isinstance(node, dict):
        for k, v in node.items():
            m, n = _cuts(v, top and k == "data")
            main, nested = main or m, nested or n
    return main, nested


def shape(op, kw, data):
    """Render like the default; add next_page_token when Clio has more, and say how to read on when rows were cut."""
    text = render(data)
    try:
        body = json.loads(text)
    except ValueError:
        return text
    chars = isinstance(body, dict) and body.get("truncated") is True and "partial" in body
    main, nested = (False, False) if chars else _cuts(body)
    token = _next_token(data)
    if isinstance(body, dict) and token and not chars:
        body["next_page_token"] = token
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    parts = []
    if token and not chars:
        parts.append(f"More rows exist. Repeat the call with page_token set to next_page_token (limit up to {MAX_PAGE}).")
    if main or chars:
        parts.append(f"Rows were cut. Repeat the call with limit={MAX_PAGE} or less and read on with page_token."
                     if any(p["py"] == "limit" for p in op["params"])
                     else "The answer was cut. Narrow it with the filters this tool offers (ids, dates).")
    if nested:
        parts.append("A list inside a record was cut; read that record on its own, or ask for fewer nested fields.")
    if not parts:
        return text
    return json.dumps({"next_page": " ".join(parts), "result": json.loads(text)}, ensure_ascii=False, separators=(",", ":"))
