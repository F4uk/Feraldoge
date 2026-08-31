"""Minimal authenticated client for the read-only OKX OnchainOS Market API."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import socket
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class OkxClientError(RuntimeError):
    """An OKX API, authentication, or network error."""

    def __init__(
        self,
        message: str,
        *,
        endpoint: str,
        code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.endpoint = endpoint
        self.code = code
        self.http_status = http_status

    @property
    def unsupported(self) -> bool:
        message = str(self).lower()
        return self.code in {"50038", "81004"} or "unsupported chain" in message

    @property
    def payment_required(self) -> bool:
        return self.http_status == 402

    @property
    def auth_required(self) -> bool:
        return self.http_status == 401 or self.code in {
            "50103",
            "50104",
            "50105",
            "50106",
            "50107",
            "50111",
            "50112",
            "50113",
            "50114",
            "50125",
        }

    @property
    def rate_limited(self) -> bool:
        return self.http_status == 429 or self.code == "50011"


class MissingCredentialsError(OkxClientError):
    """Raised when one or more mandatory read-only API credentials are absent."""


class OkxClient:
    """Small GET-only client. It contains no wallet or transaction methods."""

    BASE_URL = "https://web3.okx.com"
    HOT_TOKEN_PATH = "/api/v6/dex/market/token/hot-token"
    TOP_TRADER_PATH = "/api/v6/dex/market/token/top-trader"
    PORTFOLIO_SUPPORTED_CHAIN_PATH = "/api/v6/dex/market/portfolio/supported/chain"
    PORTFOLIO_OVERVIEW_PATH = "/api/v6/dex/market/portfolio/overview"
    PORTFOLIO_RECENT_PNL_PATH = "/api/v6/dex/market/portfolio/recent-pnl"
    PORTFOLIO_DEX_HISTORY_PATH = "/api/v6/dex/market/portfolio/dex-history"
    EVM_ADDRESS_PATTERN = re.compile(r"^0x[0-9a-fA-F]{40}$")

    def __init__(
        self,
        api_key: str,
        secret_key: str,
        passphrase: str,
        *,
        timeout_seconds: float = 20.0,
        max_attempts: int = 2,
    ) -> None:
        missing = [
            name
            for name, value in (
                ("OKX_API_KEY", api_key),
                ("OKX_SECRET_KEY", secret_key),
                ("OKX_PASSPHRASE", passphrase),
            )
            if not value
        ]
        if missing:
            raise MissingCredentialsError(
                "Missing required environment variables: " + ", ".join(missing),
                endpoint="authentication",
            )
        self.api_key = api_key
        self.secret_key = secret_key
        self.passphrase = passphrase
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max(1, max_attempts)

    @staticmethod
    def _timestamp() -> str:
        return (
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )

    def _headers(self, request_target: str) -> dict[str, str]:
        timestamp = self._timestamp()
        prehash = f"{timestamp}GET{request_target}"
        signature = base64.b64encode(
            hmac.new(
                self.secret_key.encode("utf-8"),
                prehash.encode("utf-8"),
                hashlib.sha256,
            ).digest()
        ).decode("ascii")
        return {
            "Accept": "application/json",
            "User-Agent": "robinhood-wallet-scanner-v1/1.0",
            "OK-ACCESS-KEY": self.api_key,
            "OK-ACCESS-SIGN": signature,
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": self.passphrase,
        }

    @staticmethod
    def _decode_payload(raw: bytes, endpoint: str, status: int) -> dict[str, Any]:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OkxClientError(
                "OKX returned a non-JSON response",
                endpoint=endpoint,
                http_status=status,
            ) from exc
        if not isinstance(payload, dict):
            raise OkxClientError(
                "OKX returned an unexpected JSON shape",
                endpoint=endpoint,
                http_status=status,
            )
        return payload

    def _get(
        self,
        path: str,
        params: dict[str, str],
        *,
        expected_data_type: type = list,
    ) -> Any:
        query = urlencode(params)
        request_target = f"{path}?{query}" if query else path
        endpoint = request_target
        last_error: OkxClientError | None = None

        for attempt in range(self.max_attempts):
            request = Request(
                f"{self.BASE_URL}{request_target}",
                headers=self._headers(request_target),
                method="GET",
            )
            try:
                with urlopen(request, timeout=self.timeout_seconds) as response:
                    status = response.status
                    payload = self._decode_payload(response.read(), endpoint, status)
            except HTTPError as exc:
                raw = exc.read()
                try:
                    payload = self._decode_payload(raw, endpoint, exc.code)
                    code = str(payload.get("code", "")) or None
                    message = str(payload.get("msg", "")) or f"HTTP {exc.code}"
                except OkxClientError:
                    code = None
                    message = f"HTTP {exc.code}"
                last_error = OkxClientError(
                    f"OKX request failed: {message}",
                    endpoint=endpoint,
                    code=code,
                    http_status=exc.code,
                )
                if exc.code != 429 and exc.code < 500:
                    raise last_error from exc
            except (URLError, TimeoutError, socket.timeout) as exc:
                reason = getattr(exc, "reason", exc)
                last_error = OkxClientError(
                    f"Could not reach OKX: {reason}",
                    endpoint=endpoint,
                )
            else:
                code = str(payload.get("code", ""))
                if code != "0":
                    error = OkxClientError(
                        f"OKX API error: {payload.get('msg') or 'unknown error'}",
                        endpoint=endpoint,
                        code=code or None,
                        http_status=status,
                    )
                    if error.unsupported or code not in {"50011", "50026"}:
                        raise error
                    last_error = error
                else:
                    data = payload.get("data")
                    if not isinstance(data, expected_data_type):
                        raise OkxClientError(
                            "OKX response field 'data' had an unexpected shape",
                            endpoint=endpoint,
                            http_status=status,
                        )
                    if expected_data_type is list:
                        return [item for item in data if isinstance(item, dict)]
                    return data

            if attempt + 1 < self.max_attempts:
                time.sleep(1.0)

        assert last_error is not None
        raise last_error

    def get_hot_tokens(self, chain_index: int | str, limit: int) -> list[dict[str, Any]]:
        """Get current Trending tokens without hiding risk-labelled tokens."""

        rows = self._get(
            self.HOT_TOKEN_PATH,
            {
                "rankingType": "4",
                "chainIndex": str(chain_index),
                "rankingTimeFrame": "1",
                "riskFilter": "false",
                "limit": str(min(max(limit, 1), 100)),
            },
        )
        tokens: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            address = str(row.get("tokenContractAddress") or "").strip()
            if not self.EVM_ADDRESS_PATTERN.fullmatch(address):
                continue
            normalized = address.lower()
            if normalized in seen:
                continue
            seen.add(normalized)
            tokens.append(
                {
                    "tokenAddress": normalized,
                    "symbol": str(row.get("tokenSymbol") or "").strip(),
                    "marketCap": _optional_string(row.get("marketCap")),
                    "liquidity": _optional_string(row.get("liquidity")),
                }
            )
            if len(tokens) >= limit:
                break
        return tokens

    def get_top_traders(
        self, chain_index: int | str, token_address: str, limit: int
    ) -> list[dict[str, Any]]:
        """Get profitable addresses, ordered by realized PNL by OKX."""

        rows = self._get(
            self.TOP_TRADER_PATH,
            {
                "chainIndex": str(chain_index),
                "tokenContractAddress": token_address,
                "limit": str(min(max(limit, 1), 100)),
            },
        )
        traders: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in rows:
            wallet = str(row.get("holderWalletAddress") or "").strip().lower()
            realized_pnl = _optional_string(row.get("realizedPnlUsd"))
            if (
                not self.EVM_ADDRESS_PATTERN.fullmatch(wallet)
                or realized_pnl is None
                or wallet in seen
            ):
                continue
            try:
                pnl = Decimal(realized_pnl)
            except InvalidOperation:
                continue
            if not pnl.is_finite() or pnl <= 0:
                continue
            seen.add(wallet)
            traders.append(
                {
                    "tokenAddress": token_address.lower(),
                    "walletAddress": wallet,
                    "realizedPnl": realized_pnl,
                    "roi": None,
                    "buyAmount": _optional_string(row.get("boughtAmount")),
                    "sellAmount": _optional_string(row.get("soldAmount")),
                    "buyCount": None,
                    "sellCount": None,
                }
            )
            if len(traders) >= limit:
                break
        return traders

    def get_portfolio_supported_chains(self) -> list[dict[str, Any]]:
        """Return chains supported by the Address Analysis API."""

        return self._get(self.PORTFOLIO_SUPPORTED_CHAIN_PATH, {})

    def get_portfolio_overview(
        self,
        chain_index: int | str,
        wallet_address: str,
        *,
        time_frame: int = 3,
    ) -> dict[str, Any]:
        """Return an address PNL overview. time_frame=3 means seven days."""

        return self._get(
            self.PORTFOLIO_OVERVIEW_PATH,
            {
                "chainIndex": str(chain_index),
                "walletAddress": wallet_address.lower(),
                "timeFrame": str(time_frame),
            },
            expected_data_type=dict,
        )

    def get_address_recent_pnl(
        self,
        chain_index: int | str,
        wallet_address: str,
        *,
        limit: int = 1,
    ) -> list[dict[str, Any]]:
        """Return the most recently active token PNL rows for an address."""

        data = self._get(
            self.PORTFOLIO_RECENT_PNL_PATH,
            {
                "chainIndex": str(chain_index),
                "walletAddress": wallet_address.lower(),
                "limit": str(min(max(limit, 1), 100)),
            },
            expected_data_type=dict,
        )
        rows = data.get("pnlList")
        if not isinstance(rows, list):
            return []
        return [item for item in rows if isinstance(item, dict)]

    def get_address_dex_history(
        self,
        chain_index: int | str,
        wallet_address: str,
        *,
        begin: int,
        end: int,
        transaction_types: str = "1,2",
        limit: int = 100,
        cursor: str | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return one reverse-chronological page of read-only DEX activity."""

        params = {
            "chainIndex": str(chain_index),
            "walletAddress": wallet_address.lower(),
            "begin": str(begin),
            "end": str(end),
            "type": transaction_types,
            "limit": str(min(max(limit, 1), 100)),
        }
        if cursor:
            params["cursor"] = cursor
        data = self._get(
            self.PORTFOLIO_DEX_HISTORY_PATH,
            params,
            expected_data_type=dict,
        )
        rows = data.get("transactionList")
        next_cursor = data.get("cursor")
        if not isinstance(rows, list):
            rows = []
        return (
            [item for item in rows if isinstance(item, dict)],
            str(next_cursor) if next_cursor not in (None, "", "0") else None,
        )


def _optional_string(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)
