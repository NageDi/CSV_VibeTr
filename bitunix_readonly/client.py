"""Read-only client for the Bitunix futures REST API.

The client deliberately exposes only GET requests against an allowlist of
read-only endpoints. There are no methods for placing, modifying or
cancelling orders, changing leverage or moving funds.

Credentials are read only from environment variables:

    BITUNIX_API_KEY
    BITUNIX_API_SECRET

They are never written to logs, exception messages or ``repr``.

Signing (Bitunix docs, "Sign"):
    digest = SHA256(nonce + timestamp + api_key + query_params + body)
    sign   = SHA256(digest + secret_key)
where ``query_params`` is the request parameters sorted by key in ascending
ASCII order and concatenated as ``key + value`` with no separators, and
``body`` is the compact JSON body (empty for GET).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://fapi.bitunix.com"
ENV_API_KEY = "BITUNIX_API_KEY"
ENV_API_SECRET = "BITUNIX_API_SECRET"
ENV_BASE_URL = "BITUNIX_BASE_URL"

PATH_ACCOUNT = "/api/v1/futures/account"
PATH_PENDING_POSITIONS = "/api/v1/futures/position/get_pending_positions"
PATH_PENDING_ORDERS = "/api/v1/futures/trade/get_pending_orders"

# Only these paths may ever be requested by this client.
READ_ONLY_PATHS = frozenset({PATH_ACCOUNT, PATH_PENDING_POSITIONS, PATH_PENDING_ORDERS})

# Transport signature: (method, url, headers, timeout) -> (status, body_text)
Transport = Callable[[str, str, Dict[str, str], float], Tuple[int, str]]


class BitunixConfigError(RuntimeError):
    """Raised when credentials are missing from the environment."""


class BitunixAPIError(RuntimeError):
    """Raised when the API returns an HTTP error or a non-zero ``code``.

    The message never contains request headers or credentials.
    """

    def __init__(self, message: str, *, http_status: Optional[int] = None,
                 code: Optional[int] = None, path: Optional[str] = None) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.code = code
        self.path = path


def _clean_params(params: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """Drop ``None`` values and convert the rest to strings."""
    out: Dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        out[str(key)] = str(value)
    return out


def build_query_string_for_sign(params: Optional[Mapping[str, Any]]) -> str:
    """Return ``key1value1key2value2...`` sorted by key (ASCII ascending)."""
    cleaned = _clean_params(params)
    return "".join(f"{k}{cleaned[k]}" for k in sorted(cleaned))


def sign_request(*, api_key: str, secret_key: str, nonce: str, timestamp: str,
                 query_params: str = "", body: str = "") -> str:
    """Compute the Bitunix request signature (double SHA-256, hex)."""
    digest = hashlib.sha256(
        (nonce + timestamp + api_key + query_params + body).encode("utf-8")
    ).hexdigest()
    return hashlib.sha256((digest + secret_key).encode("utf-8")).hexdigest()


def _default_transport(method: str, url: str, headers: Dict[str, str],
                       timeout: float) -> Tuple[int, str]:
    request = urllib.request.Request(url, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:  # non-2xx still has a body
        return exc.code, exc.read().decode("utf-8", errors="replace")


class BitunixReadOnlyClient:
    """Minimal read-only Bitunix futures client.

    Use :meth:`from_env` in real code so that keys come from the environment.
    """

    def __init__(self, api_key: str, secret_key: str, *,
                 base_url: str = DEFAULT_BASE_URL, timeout: float = 10.0,
                 transport: Optional[Transport] = None,
                 clock: Callable[[], float] = time.time,
                 nonce_factory: Callable[[], str] = lambda: secrets.token_hex(16)) -> None:
        if not api_key or not secret_key:
            raise BitunixConfigError("API key and secret must be non-empty")
        self._api_key = api_key
        self._secret_key = secret_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport or _default_transport
        self._clock = clock
        self._nonce_factory = nonce_factory

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None,
                 **kwargs: Any) -> "BitunixReadOnlyClient":
        env = os.environ if environ is None else environ
        api_key = env.get(ENV_API_KEY, "").strip()
        secret_key = env.get(ENV_API_SECRET, "").strip()
        missing = [name for name, value in ((ENV_API_KEY, api_key),
                                            (ENV_API_SECRET, secret_key)) if not value]
        if missing:
            raise BitunixConfigError(
                "Missing environment variable(s): " + ", ".join(missing)
            )
        base_url = env.get(ENV_BASE_URL, "").strip() or DEFAULT_BASE_URL
        kwargs.setdefault("base_url", base_url)
        return cls(api_key, secret_key, **kwargs)

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self._base_url!r}, api_key=***)"

    # ------------------------------------------------------------------ core
    def _get(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Any:
        if path not in READ_ONLY_PATHS:
            raise ValueError(f"Path is not in the read-only allowlist: {path}")

        cleaned = _clean_params(params)
        nonce = self._nonce_factory()
        timestamp = str(int(self._clock() * 1000))
        signature = sign_request(
            api_key=self._api_key,
            secret_key=self._secret_key,
            nonce=nonce,
            timestamp=timestamp,
            query_params=build_query_string_for_sign(cleaned),
            body="",
        )
        headers = {
            "api-key": self._api_key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": signature,
            "Content-Type": "application/json",
            "language": "en-US",
        }
        query = urllib.parse.urlencode(sorted(cleaned.items()))
        url = f"{self._base_url}{path}" + (f"?{query}" if query else "")

        logger.debug("Bitunix GET %s params=%s", path, sorted(cleaned))
        status, text = self._transport("GET", url, headers, self._timeout)

        try:
            payload = json.loads(text) if text else {}
        except ValueError:
            raise BitunixAPIError(
                f"Non-JSON response from {path} (HTTP {status})",
                http_status=status, path=path,
            ) from None

        if status >= 400:
            raise BitunixAPIError(
                f"HTTP {status} from {path}: {payload.get('msg', '') if isinstance(payload, dict) else ''}",
                http_status=status,
                code=payload.get("code") if isinstance(payload, dict) else None,
                path=path,
            )
        if not isinstance(payload, dict) or payload.get("code") != 0:
            code = payload.get("code") if isinstance(payload, dict) else None
            msg = payload.get("msg", "") if isinstance(payload, dict) else ""
            raise BitunixAPIError(f"Bitunix error {code} on {path}: {msg}",
                                  http_status=status, code=code, path=path)
        return payload.get("data")

    # ------------------------------------------------------------- read-only
    def get_account(self, margin_coin: str = "USDT") -> Dict[str, Any]:
        """Futures account balance for one margin coin."""
        data = self._get(PATH_ACCOUNT, {"marginCoin": margin_coin})
        if isinstance(data, list):  # tolerate list-shaped responses
            return data[0] if data else {}
        return data or {}

    def get_pending_positions(self, symbol: Optional[str] = None,
                              position_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Open positions, optionally filtered by symbol or position id."""
        data = self._get(PATH_PENDING_POSITIONS,
                         {"symbol": symbol, "positionId": position_id})
        return list(data or [])

    def get_pending_orders(self, symbol: Optional[str] = None, *,
                           limit: int = 100, skip: int = 0,
                           order_type: Optional[str] = "LIMIT") -> List[Dict[str, Any]]:
        """Open (not yet filled) orders. By default only LIMIT orders.

        Pass ``order_type=None`` to return all pending order types.
        """
        if not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100")
        data = self._get(PATH_PENDING_ORDERS,
                         {"symbol": symbol, "limit": limit, "skip": skip}) or {}
        orders = list(data.get("orderList") or [])
        if order_type is not None:
            orders = [o for o in orders if o.get("orderType") == order_type]
        return orders
