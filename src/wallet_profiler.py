"""V1.1 wallet profiling built on top of the existing V1 rankings."""

from __future__ import annotations

import csv
import io
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

from .okx_client import OkxClient, OkxClientError
from .storage import JsonStorage
from .wallet_ranker import aggregate_wallets


TIER_ORDER = {"TIER_A": 0, "TIER_B": 1, "WATCH": 2, "LOW_PRIORITY": 3}
SIZE_ORDER = {"EXCELLENT": 0, "GOOD": 1, "LARGE": 2, "VERY_LARGE": 3, "UNKNOWN": 4}
TOKEN_COUNT_KEYS = (
    "over500Percent",
    "zeroTo500Percent",
    "zeroToMinus50Percent",
    "overMinus50Percent",
)


def run_v1_1(
    project_root: Path,
    client: OkxClient,
    chain_index: int,
    min_profitable_tokens: int,
    *,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Profile every existing V1 candidate and write only V1.1 artifacts."""

    storage = JsonStorage(project_root)
    storage.initialize()
    rankings = aggregate_wallets(storage.load_token_wallets())
    candidates = [
        row for row in rankings if row["profitableTokens"] >= min_profitable_tokens
    ]
    generated_time = (now or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)
    generated_at = _format_time(generated_time)

    supported_chains = client.get_portfolio_supported_chains()
    if not any(str(row.get("chainIndex")) == str(chain_index) for row in supported_chains):
        raise OkxClientError(
            f"Address Analysis API does not list chainIndex={chain_index} as supported",
            endpoint=client.PORTFOLIO_SUPPORTED_CHAIN_PATH,
            code="50038",
        )

    profiles: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for candidate in candidates:
        wallet = candidate["wallet"]
        overview: dict[str, Any] = {}
        overview_status = "OK"
        try:
            overview = client.get_portfolio_overview(
                chain_index, wallet, time_frame=3
            )
        except OkxClientError as exc:
            overview_status = _error_status(exc)
            errors.append(_error_record(wallet, "overview", exc, overview_status))

        recent_rows: list[dict[str, Any]] = []
        activity_fetch_status = "OK"
        try:
            recent_rows = client.get_address_recent_pnl(
                chain_index, wallet, limit=1
            )
        except OkxClientError as exc:
            activity_fetch_status = _error_status(exc)
            errors.append(_error_record(wallet, "recent-pnl", exc, activity_fetch_status))

        seven_day_pnl = _decimal(overview.get("realizedPnlUsd"))
        seven_day_win_rate = _decimal(overview.get("winRate"))
        seven_day_buy_count = _integer(overview.get("buyTxCount"))
        seven_day_sell_count = _integer(overview.get("sellTxCount"))
        average_buy_usd = _decimal(overview.get("avgBuyValueUsd"))
        # OKX documents these as transaction volume but does not state the currency.
        # Keep the requested USD fields null instead of guessing from the values.
        seven_day_buy_volume = None
        seven_day_sell_volume = None
        seven_day_token_count = _token_count(overview.get("tokenCountByPnlPercent"))
        last_active_time = _latest_active_time(recent_rows)
        size_match = classify_size(average_buy_usd)
        activity_status = classify_activity(last_active_time, generated_time)
        tier = classify_tier(
            profitable_tokens=int(candidate["profitableTokens"]),
            seven_day_pnl=seven_day_pnl,
            seven_day_win_rate=seven_day_win_rate,
            seven_day_buy_count=seven_day_buy_count,
            average_buy_usd=average_buy_usd,
            activity_status=activity_status,
        )
        profiles.append(
            {
                "wallet": wallet,
                "tier": tier,
                "profitableTokens": int(candidate["profitableTokens"]),
                "totalRealizedPnl": str(candidate["totalRealizedPnl"]),
                "sevenDayRealizedPnl": _decimal_string(seven_day_pnl),
                "sevenDayWinRate": _decimal_string(seven_day_win_rate),
                "sevenDayBuyCount": seven_day_buy_count,
                "sevenDaySellCount": seven_day_sell_count,
                "averageBuyValueUsd": _decimal_string(average_buy_usd),
                "sizeMatch": size_match,
                "lastActiveTime": last_active_time,
                "activityStatus": activity_status,
                "sevenDayTokenCount": seven_day_token_count,
                "sevenDayBuyVolumeUsd": _decimal_string(seven_day_buy_volume),
                "sevenDaySellVolumeUsd": _decimal_string(seven_day_sell_volume),
                "tokens": [item["symbol"] for item in candidate["tokens"]],
                "profileFetchStatus": overview_status,
                "activityFetchStatus": activity_fetch_status,
            }
        )

    profiles.sort(key=_profile_sort_key)
    for rank, profile in enumerate(profiles, start=1):
        profile["rank"] = rank

    JsonStorage.write_json(
        storage.data_dir / "v1_1_profiles.json",
        {
            "generatedAt": generated_at,
            "chainIndex": str(chain_index),
            "inputCandidates": len(candidates),
            "profiles": profiles,
            "errors": errors,
        },
    )
    _write_csv(storage.reports_dir / "v1_1_wallets.csv", profiles)
    _write_markdown(
        storage.reports_dir / "v1_1_top20.md", profiles[:20], generated_at
    )

    tier_counts = Counter(profile["tier"] for profile in profiles)
    summary = {
        "generatedAt": generated_at,
        "chainIndex": str(chain_index),
        "portfolioChainSupported": True,
        "inputCandidates": len(candidates),
        "profileRequestsSucceeded": sum(
            profile["profileFetchStatus"] == "OK" for profile in profiles
        ),
        "profileRequestsFailed": sum(
            profile["profileFetchStatus"] != "OK" for profile in profiles
        ),
        "activityRequestsSucceeded": sum(
            profile["activityFetchStatus"] == "OK" for profile in profiles
        ),
        "activityRequestsFailed": sum(
            profile["activityFetchStatus"] != "OK" for profile in profiles
        ),
        "sevenDayPnlAvailable": sum(
            profile["sevenDayRealizedPnl"] is not None for profile in profiles
        ),
        "sevenDayWinRateAvailable": sum(
            profile["sevenDayWinRate"] is not None for profile in profiles
        ),
        "averageBuyUsdAvailable": sum(
            profile["averageBuyValueUsd"] is not None for profile in profiles
        ),
        "lastActiveTimeAvailable": sum(
            profile["lastActiveTime"] is not None for profile in profiles
        ),
        "tierA": tier_counts["TIER_A"],
        "tierB": tier_counts["TIER_B"],
        "watch": tier_counts["WATCH"],
        "lowPriority": tier_counts["LOW_PRIORITY"],
        "errors": errors,
        "top20": [_summary_profile(profile) for profile in profiles[:20]],
    }
    return summary


def classify_size(average_buy_usd: Decimal | None) -> str:
    if average_buy_usd is None or average_buy_usd <= 0:
        return "UNKNOWN"
    if Decimal("20") <= average_buy_usd <= Decimal("300"):
        return "EXCELLENT"
    if average_buy_usd <= Decimal("500"):
        return "GOOD"
    if average_buy_usd <= Decimal("2000"):
        return "LARGE"
    return "VERY_LARGE"


def classify_activity(last_active_time: str | None, now: datetime) -> str:
    if last_active_time is None:
        return "UNKNOWN"
    try:
        active_time = datetime.fromisoformat(last_active_time.replace("Z", "+00:00"))
    except ValueError:
        return "UNKNOWN"
    age_hours = max(Decimal("0"), Decimal(str((now - active_time).total_seconds())) / Decimal("3600"))
    if age_hours <= 24:
        return "ACTIVE"
    if age_hours <= 72:
        return "RECENT"
    return "STALE"


def classify_tier(
    *,
    profitable_tokens: int,
    seven_day_pnl: Decimal | None,
    seven_day_win_rate: Decimal | None,
    seven_day_buy_count: int | None,
    average_buy_usd: Decimal | None,
    activity_status: str,
) -> str:
    if (
        (seven_day_pnl is not None and seven_day_pnl < 0)
        or activity_status == "STALE"
        or (average_buy_usd is not None and average_buy_usd > Decimal("2000"))
    ):
        return "LOW_PRIORITY"
    active = activity_status in {"ACTIVE", "RECENT"}
    if (
        profitable_tokens >= 4
        and seven_day_pnl is not None
        and seven_day_pnl > 0
        and seven_day_win_rate is not None
        and seven_day_win_rate >= Decimal("60")
        and seven_day_buy_count is not None
        and seven_day_buy_count >= 10
        and average_buy_usd is not None
        and Decimal("20") <= average_buy_usd <= Decimal("500")
        and active
    ):
        return "TIER_A"
    if (
        profitable_tokens >= 3
        and seven_day_pnl is not None
        and seven_day_pnl > 0
        and seven_day_win_rate is not None
        and seven_day_win_rate >= Decimal("50")
        and seven_day_buy_count is not None
        and seven_day_buy_count >= 10
        and average_buy_usd is not None
        and average_buy_usd <= Decimal("1000")
        and active
    ):
        return "TIER_B"
    return "WATCH"


def _profile_sort_key(profile: dict[str, Any]) -> tuple[Any, ...]:
    win_rate = _decimal(profile.get("sevenDayWinRate"))
    seven_day_pnl = _decimal(profile.get("sevenDayRealizedPnl"))
    return (
        TIER_ORDER[profile["tier"]],
        -int(profile["profitableTokens"]),
        -(win_rate if win_rate is not None else Decimal("-Infinity")),
        SIZE_ORDER[profile["sizeMatch"]],
        -(seven_day_pnl if seven_day_pnl is not None else Decimal("-Infinity")),
        profile["wallet"],
    )


def _write_csv(path: Path, profiles: list[dict[str, Any]]) -> None:
    output = io.StringIO(newline="")
    fields = [
        "rank",
        "wallet",
        "tier",
        "profitable_tokens",
        "total_realized_pnl",
        "7d_realized_pnl",
        "7d_win_rate",
        "7d_buy_count",
        "7d_sell_count",
        "avg_buy_value_usd",
        "size_match",
        "last_active_time",
        "activity_status",
        "7d_token_count",
        "7d_buy_volume_usd",
        "7d_sell_volume_usd",
        "tokens",
        "profile_fetch_status",
        "activity_fetch_status",
    ]
    writer = csv.DictWriter(output, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for profile in profiles:
        writer.writerow(
            {
                "rank": profile["rank"],
                "wallet": profile["wallet"],
                "tier": profile["tier"],
                "profitable_tokens": profile["profitableTokens"],
                "total_realized_pnl": _money(profile["totalRealizedPnl"]),
                "7d_realized_pnl": _money(profile["sevenDayRealizedPnl"]),
                "7d_win_rate": _number(profile["sevenDayWinRate"]),
                "7d_buy_count": _blank(profile["sevenDayBuyCount"]),
                "7d_sell_count": _blank(profile["sevenDaySellCount"]),
                "avg_buy_value_usd": _money(profile["averageBuyValueUsd"]),
                "size_match": profile["sizeMatch"],
                "last_active_time": _blank(profile["lastActiveTime"]),
                "activity_status": profile["activityStatus"],
                "7d_token_count": _blank(profile["sevenDayTokenCount"]),
                "7d_buy_volume_usd": _money(profile["sevenDayBuyVolumeUsd"]),
                "7d_sell_volume_usd": _money(profile["sevenDaySellVolumeUsd"]),
                "tokens": "; ".join(profile["tokens"]),
                "profile_fetch_status": profile["profileFetchStatus"],
                "activity_fetch_status": profile["activityFetchStatus"],
            }
        )
    JsonStorage.write_text(path, output.getvalue())


def _write_markdown(path: Path, profiles: list[dict[str, Any]], generated_at: str) -> None:
    lines = [
        "# V1.1 Small-Capital Profitable Wallets",
        "",
        f"Generated at: {generated_at}",
        "",
    ]
    if not profiles:
        lines.extend(["No V1 wallet meets profitable_tokens >= 3.", ""])
    for profile in profiles:
        lines.extend(
            [
                f"## Rank {profile['rank']}",
                "",
                f"Wallet: `{profile['wallet']}`  ",
                f"Tier: {profile['tier']}  ",
                f"Profitable Tokens: {profile['profitableTokens']}  ",
                f"Total Realized PNL: {_display_money(profile['totalRealizedPnl'])}  ",
                f"7D Realized PNL: {_display_money(profile['sevenDayRealizedPnl'])}  ",
                f"7D Win Rate: {_display_percent(profile['sevenDayWinRate'])}  ",
                f"7D Buy / Sell Count: {_display(profile['sevenDayBuyCount'])} / {_display(profile['sevenDaySellCount'])}  ",
                f"Average Buy: {_display_money(profile['averageBuyValueUsd'])}  ",
                f"Size Match: {profile['sizeMatch']}  ",
                f"Last Active: {_display(profile['lastActiveTime'])}  ",
                f"Activity: {profile['activityStatus']}  ",
                "Tokens: " + ", ".join(profile["tokens"]),
                "",
            ]
        )
    JsonStorage.write_text(path, "\n".join(lines))


def _token_count(value: Any) -> int | None:
    if not isinstance(value, dict):
        return None
    counts = [_integer(value.get(key)) for key in TOKEN_COUNT_KEYS]
    if any(count is None for count in counts):
        return None
    return sum(count for count in counts if count is not None)


def _latest_active_time(rows: list[dict[str, Any]]) -> str | None:
    timestamps = [
        value
        for row in rows
        if (value := _integer(row.get("lastActiveTimestamp"))) is not None
        and value >= 0
    ]
    if not timestamps:
        return None
    return datetime.fromtimestamp(max(timestamps) / 1000, tz=timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _integer(value: Any) -> int | None:
    parsed = _decimal(value)
    if parsed is None or parsed != parsed.to_integral_value():
        return None
    return int(parsed)


def _decimal_string(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _money(value: Any) -> str:
    parsed = _decimal(value)
    if parsed is None:
        return ""
    return format(parsed.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _number(value: Any) -> str:
    parsed = _decimal(value)
    return "" if parsed is None else format(parsed, "f")


def _blank(value: Any) -> Any:
    return "" if value is None else value


def _display(value: Any) -> str:
    return "N/A" if value is None else str(value)


def _display_money(value: Any) -> str:
    parsed = _decimal(value)
    if parsed is None:
        return "N/A"
    sign = "+" if parsed >= 0 else "-"
    amount = abs(parsed).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{sign}${amount:,.2f}"


def _display_percent(value: Any) -> str:
    parsed = _decimal(value)
    return "N/A" if parsed is None else f"{parsed:.2f}%"


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _error_status(exc: OkxClientError) -> str:
    if exc.unsupported:
        return "UNSUPPORTED"
    if exc.payment_required:
        return "PAYMENT_REQUIRED"
    if exc.auth_required:
        return "AUTH_REQUIRED"
    if exc.rate_limited:
        return "RATE_LIMITED"
    return "ERROR"


def _error_record(
    wallet: str, operation: str, exc: OkxClientError, status: str
) -> dict[str, Any]:
    return {
        "wallet": wallet,
        "operation": operation,
        "status": status,
        "endpoint": exc.endpoint,
        "code": exc.code,
        "httpStatus": exc.http_status,
        "message": str(exc),
    }


def _summary_profile(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank": profile["rank"],
        "wallet": profile["wallet"],
        "tier": profile["tier"],
        "profitableTokens": profile["profitableTokens"],
        "sevenDayRealizedPnl": profile["sevenDayRealizedPnl"],
        "sevenDayWinRate": profile["sevenDayWinRate"],
        "averageBuyValueUsd": profile["averageBuyValueUsd"],
        "sizeMatch": profile["sizeMatch"],
        "activityStatus": profile["activityStatus"],
    }
