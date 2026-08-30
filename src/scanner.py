"""Scanning loop, delayed rescan scheduling, and persistent state transitions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .okx_client import OkxClient, OkxClientError
from .storage import JsonStorage
from .wallet_ranker import aggregate_wallets, write_reports


@dataclass(frozen=True)
class ScannerConfig:
    chain_index: int
    scan_interval_minutes: int
    hot_token_limit: int
    top_trader_limit: int
    min_profitable_tokens: int
    rescan_delays_minutes: tuple[int, ...]


def load_config(path: Path) -> ScannerConfig:
    """Parse the deliberately small config.yaml without a third-party YAML package."""

    parsed: dict[str, Any] = {}
    current_list: str | None = None
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            line = raw_line.split("#", 1)[0].rstrip()
            if not line.strip():
                continue
            stripped = line.strip()
            if stripped.startswith("-"):
                if current_list is None:
                    raise ValueError(f"Unexpected list item at {path}:{line_number}")
                parsed[current_list].append(_parse_scalar(stripped[1:].strip()))
                continue
            if ":" not in stripped:
                raise ValueError(f"Expected key: value at {path}:{line_number}")
            key, raw_value = stripped.split(":", 1)
            key = key.strip()
            raw_value = raw_value.strip()
            if not raw_value:
                parsed[key] = []
                current_list = key
            else:
                parsed[key] = _parse_scalar(raw_value)
                current_list = None

    required = {
        "chain_index",
        "scan_interval_minutes",
        "hot_token_limit",
        "top_trader_limit",
        "min_profitable_tokens",
        "rescan_delays_minutes",
    }
    missing = sorted(required - parsed.keys())
    if missing:
        raise ValueError("Missing config keys: " + ", ".join(missing))
    config = ScannerConfig(
        chain_index=int(parsed["chain_index"]),
        scan_interval_minutes=int(parsed["scan_interval_minutes"]),
        hot_token_limit=int(parsed["hot_token_limit"]),
        top_trader_limit=int(parsed["top_trader_limit"]),
        min_profitable_tokens=int(parsed["min_profitable_tokens"]),
        rescan_delays_minutes=tuple(
            sorted({int(value) for value in parsed["rescan_delays_minutes"]})
        ),
    )
    _validate_config(config)
    return config


def _parse_scalar(value: str) -> Any:
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        return value[1:-1]
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    try:
        return int(value)
    except ValueError:
        return value


def _validate_config(config: ScannerConfig) -> None:
    if config.chain_index <= 0:
        raise ValueError("chain_index must be positive")
    if config.scan_interval_minutes <= 0:
        raise ValueError("scan_interval_minutes must be positive")
    if not 1 <= config.hot_token_limit <= 100:
        raise ValueError("hot_token_limit must be between 1 and 100")
    if not 1 <= config.top_trader_limit <= 100:
        raise ValueError("top_trader_limit must be between 1 and 100")
    if config.min_profitable_tokens <= 0:
        raise ValueError("min_profitable_tokens must be positive")
    if any(delay <= 0 for delay in config.rescan_delays_minutes):
        raise ValueError("rescan delays must be positive")


class Scanner:
    def __init__(
        self,
        config: ScannerConfig,
        client: OkxClient,
        storage: JsonStorage,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.storage = storage
        self.now = now or (lambda: datetime.now(timezone.utc))

    def run_once(self) -> dict[str, Any]:
        run_time = self.now().astimezone(timezone.utc)
        run_time_text = _format_time(run_time)
        self.storage.initialize()
        tokens = self.storage.load_tokens()
        token_wallets = self.storage.load_token_wallets()
        summary: dict[str, Any] = {
            "runAt": run_time_text,
            "hotTokensStatus": "OK",
            "hotTokensReceived": 0,
            "newTokens": 0,
            "topTraderStatus": "OK",
            "topTraderRequestsSucceeded": 0,
            "topTraderTokensSucceeded": 0,
            "topTraderEmptyResponses": 0,
            "topTraderWalletRowsReceived": 0,
            "missedRescanWindows": 0,
            "errors": [],
        }

        try:
            hot_tokens = self.client.get_hot_tokens(
                self.config.chain_index, self.config.hot_token_limit
            )
        except OkxClientError as exc:
            status = _classify_error(exc)
            summary["hotTokensStatus"] = status
            summary["errors"].append(_error_record(exc, status))
            return self._finish(summary, tokens, token_wallets, run_time_text)

        summary["hotTokensReceived"] = len(hot_tokens)
        new_addresses = self._update_token_sightings(tokens, hot_tokens, run_time_text)
        summary["newTokens"] = len(new_addresses)
        self.storage.save_tokens(tokens)

        successful_nonempty_tokens: set[str] = set()
        stop_scanning = False
        for token in tokens:
            first_seen = _parse_time(str(token["firstSeenTime"]))
            completed = token.setdefault("completedScans", {})
            errors = token.setdefault("scanErrors", {})
            missed = token.setdefault("missedScans", {})
            due_delays = [
                delay
                for delay in (0, *self.config.rescan_delays_minutes)
                if not completed.get(str(delay))
                and errors.get(str(delay), {}).get("status") != "UNSUPPORTED"
                and not missed.get(str(delay))
                and run_time >= first_seen + timedelta(minutes=delay)
            ]
            if len(due_delays) > 1:
                for missed_delay in due_delays[:-1]:
                    errors.pop(str(missed_delay), None)
                    missed[str(missed_delay)] = {
                        "status": "MISSED",
                        "dueAt": _format_time(
                            first_seen + timedelta(minutes=missed_delay)
                        ),
                        "markedAt": run_time_text,
                        "reason": "A newer rescan window was already due; no duplicate snapshot was fabricated.",
                    }
                    summary["missedRescanWindows"] += 1
                self.storage.save_tokens(tokens)
                due_delays = due_delays[-1:]

            for delay in due_delays:
                delay_key = str(delay)
                try:
                    traders = self.client.get_top_traders(
                        self.config.chain_index,
                        str(token["tokenAddress"]),
                        self.config.top_trader_limit,
                    )
                except OkxClientError as exc:
                    status = _classify_error(exc)
                    errors[delay_key] = {
                        "status": status,
                        "attemptedAt": run_time_text,
                        "code": exc.code,
                        "message": str(exc),
                    }
                    summary["errors"].append(
                        {
                            **_error_record(exc, status),
                            "tokenAddress": token["tokenAddress"],
                            "symbol": token.get("symbol", ""),
                            "delayMinutes": delay,
                        }
                    )
                    self.storage.save_tokens(tokens)
                    if status in {
                        "AUTH_REQUIRED",
                        "PAYMENT_REQUIRED",
                        "RATE_LIMITED",
                        "UNSUPPORTED",
                    }:
                        summary["topTraderStatus"] = status
                        stop_scanning = True
                    continue

                completed[delay_key] = run_time_text
                errors.pop(delay_key, None)
                self._merge_traders(
                    token_wallets,
                    token,
                    traders,
                    delay,
                    run_time_text,
                )
                summary["topTraderRequestsSucceeded"] += 1
                summary["topTraderWalletRowsReceived"] += len(traders)
                if traders:
                    successful_nonempty_tokens.add(str(token["tokenAddress"]))
                else:
                    summary["topTraderEmptyResponses"] += 1
                self.storage.save_token_wallets(token_wallets)
                self.storage.save_tokens(tokens)

            if stop_scanning:
                break

        summary["topTraderTokensSucceeded"] = len(successful_nonempty_tokens)
        if summary["errors"] and summary["topTraderStatus"] == "OK":
            summary["topTraderStatus"] = "PARTIAL_ERROR"
        return self._finish(summary, tokens, token_wallets, run_time_text)

    def _update_token_sightings(
        self,
        tokens: list[dict[str, Any]],
        hot_tokens: list[dict[str, Any]],
        seen_at: str,
    ) -> set[str]:
        existing = {
            str(item.get("tokenAddress") or "").lower(): item for item in tokens
        }
        seen_this_round: set[str] = set()
        new_addresses: set[str] = set()
        for hot in hot_tokens:
            address = str(hot["tokenAddress"]).lower()
            if address in seen_this_round:
                continue
            seen_this_round.add(address)
            if address in existing:
                token = existing[address]
                token["lastSeenTime"] = seen_at
                token["timesSeen"] = int(token.get("timesSeen", 0)) + 1
                token["symbol"] = hot.get("symbol") or token.get("symbol", "")
                if hot.get("marketCap") is not None:
                    token["marketCap"] = hot.get("marketCap")
                if hot.get("liquidity") is not None:
                    token["liquidity"] = hot.get("liquidity")
                continue
            token = {
                "tokenAddress": address,
                "symbol": hot.get("symbol", ""),
                "firstSeenTime": seen_at,
                "lastSeenTime": seen_at,
                "timesSeen": 1,
                "marketCap": hot.get("marketCap"),
                "liquidity": hot.get("liquidity"),
                "completedScans": {},
                "scanErrors": {},
            }
            tokens.append(token)
            existing[address] = token
            new_addresses.add(address)
        return new_addresses

    @staticmethod
    def _merge_traders(
        token_wallets: dict[str, dict[str, Any]],
        token: dict[str, Any],
        traders: list[dict[str, Any]],
        delay_minutes: int,
        scanned_at: str,
    ) -> None:
        token_address = str(token["tokenAddress"]).lower()
        token_record = token_wallets.setdefault(
            token_address,
            {
                "tokenAddress": token_address,
                "symbol": token.get("symbol", ""),
                "wallets": [],
                "scans": [],
            },
        )
        token_record["symbol"] = token.get("symbol", "")
        token_record["lastScannedTime"] = scanned_at
        scans = token_record.setdefault("scans", [])
        scan_record = {
            "delayMinutes": delay_minutes,
            "scannedAt": scanned_at,
            "walletCount": len(traders),
        }
        existing_scan = next(
            (
                item
                for item in scans
                if isinstance(item, dict)
                and int(item.get("delayMinutes", -1)) == delay_minutes
            ),
            None,
        )
        if existing_scan is None:
            scans.append(scan_record)
        else:
            existing_scan.update(scan_record)
        wallets = token_record.setdefault("wallets", [])
        existing = {
            str(item.get("walletAddress") or "").lower(): item
            for item in wallets
            if isinstance(item, dict)
        }
        for trader in traders:
            wallet = str(trader["walletAddress"]).lower()
            if wallet in existing:
                item = existing[wallet]
                first_seen = item.get("firstSeenTime", scanned_at)
                delays = sorted(
                    {
                        *[int(value) for value in item.get("scanDelaysMinutes", [])],
                        delay_minutes,
                    }
                )
                item.update(trader)
                item["firstSeenTime"] = first_seen
                item["lastSeenTime"] = scanned_at
                item["timesSeen"] = len(delays)
                item["scanDelaysMinutes"] = delays
            else:
                item = {
                    **trader,
                    "firstSeenTime": scanned_at,
                    "lastSeenTime": scanned_at,
                    "timesSeen": 1,
                    "scanDelaysMinutes": [delay_minutes],
                }
                wallets.append(item)
                existing[wallet] = item
        wallets.sort(key=lambda item: str(item.get("walletAddress", "")))

    def _finish(
        self,
        summary: dict[str, Any],
        tokens: list[dict[str, Any]],
        token_wallets: dict[str, dict[str, Any]],
        generated_at: str,
    ) -> dict[str, Any]:
        all_rankings = aggregate_wallets(token_wallets)
        candidates = write_reports(
            self.storage.reports_dir,
            all_rankings,
            self.config.min_profitable_tokens,
            generated_at,
        )
        summary.update(
            {
                "storedHotTokens": len(tokens),
                "storedTokensWithWallets": sum(
                    1 for item in token_wallets.values() if item.get("wallets")
                ),
                "uniqueWallets": len(all_rankings),
                "walletsInAtLeast2Tokens": sum(
                    1 for row in all_rankings if row["profitableTokens"] >= 2
                ),
                "walletsInAtLeast3Tokens": sum(
                    1 for row in all_rankings if row["profitableTokens"] >= 3
                ),
                "finalCandidates": len(candidates),
                "top20": [_summary_wallet(row, rank) for rank, row in enumerate(candidates[:20], 1)],
            }
        )
        return summary


def _summary_wallet(row: dict[str, Any], rank: int) -> dict[str, Any]:
    return {
        "rank": rank,
        "wallet": row["wallet"],
        "profitableTokens": row["profitableTokens"],
        "totalRealizedPnl": str(row["totalRealizedPnl"]),
        "averagePnlPerToken": str(row["averagePnlPerToken"]),
        "tokens": [item["symbol"] for item in row["tokens"]],
    }


def _error_record(exc: OkxClientError, status: str) -> dict[str, Any]:
    return {
        "status": status,
        "endpoint": exc.endpoint,
        "code": exc.code,
        "httpStatus": exc.http_status,
        "message": str(exc),
    }


def _classify_error(exc: OkxClientError) -> str:
    if exc.unsupported:
        return "UNSUPPORTED"
    if exc.payment_required:
        return "PAYMENT_REQUIRED"
    if exc.auth_required:
        return "AUTH_REQUIRED"
    if exc.rate_limited:
        return "RATE_LIMITED"
    return "ERROR"


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
