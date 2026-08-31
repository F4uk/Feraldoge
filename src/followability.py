"""V1.2 followability analysis for only the V1.1 Top 10 wallets."""

from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

from .okx_client import OkxClient, OkxClientError
from .storage import JsonStorage


BUY = "1"
SELL = "2"
TARGET_BUYS = 50
PAGE_SIZE = 100
MAX_PAGES = 10
MIN_RELIABLE_ROUND_TRIPS = 3
AMOUNT_MATCH_TOLERANCE = Decimal("0.05")
FOLLOWABILITY_ORDER = {"A": 0, "B": 1, "C": 2, "D": 3, "UNKNOWN": 4}
RECOMMENDATION_ORDER = {
    "STRONG_FOLLOW": 0,
    "FOLLOW": 1,
    "WATCH": 2,
    "AVOID": 3,
}


def run_v1_2(
    project_root: Path,
    client: OkxClient,
    chain_index: int,
    *,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Analyze recent activity for at most the first ten V1.1 profiles."""

    storage = JsonStorage(project_root)
    storage.initialize()
    profile_path = storage.data_dir / "v1_1_profiles.json"
    profile_payload = JsonStorage.read_json(profile_path, None)
    if not isinstance(profile_payload, dict):
        raise ValueError(f"{profile_path} must contain the V1.1 profile object")
    profiles = profile_payload.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError(f"{profile_path} field 'profiles' must be a list")
    ranked_profiles = sorted(
        (row for row in profiles if isinstance(row, dict)),
        key=lambda row: _integer(row.get("rank")) or 10**9,
    )[:10]

    supported_chains = client.get_portfolio_supported_chains()
    if not any(str(row.get("chainIndex")) == str(chain_index) for row in supported_chains):
        raise OkxClientError(
            f"Address Analysis API does not list chainIndex={chain_index} as supported",
            endpoint=client.PORTFOLIO_SUPPORTED_CHAIN_PATH,
            code="50038",
        )

    generated_time = (now or (lambda: datetime.now(timezone.utc)))().astimezone(
        timezone.utc
    )
    # Leave a small indexing/clock-skew margin at the newest edge. OKX otherwise
    # sometimes rejects an end timestamp marginally ahead of its indexed time.
    window_end = generated_time - timedelta(minutes=10)
    window_begin = window_end - timedelta(days=30)
    begin_ms = int(window_begin.timestamp() * 1000)
    end_ms = int(window_end.timestamp() * 1000)

    results: list[dict[str, Any]] = []
    wallet_payloads: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for profile in ranked_profiles:
        wallet = str(profile.get("wallet") or "").lower()
        fetch_status = "OK"
        pages_read = 0
        raw_rows: list[dict[str, Any]] = []
        try:
            raw_rows, pages_read = _fetch_recent_rows(
                client,
                chain_index,
                wallet,
                begin_ms,
                end_ms,
            )
        except OkxClientError as exc:
            fetch_status = _error_status(exc)
            errors.append(_error_record(wallet, exc, fetch_status))

        normalized = [
            transaction
            for row in raw_rows
            if (transaction := _normalize_transaction(wallet, row)) is not None
        ]
        normalized.sort(key=lambda row: row["_timestampMs"], reverse=True)
        valid_buys = [row for row in normalized if _valid_buy(row)][:TARGET_BUYS]
        if len(valid_buys) == TARGET_BUYS:
            cutoff = valid_buys[-1]["_timestampMs"]
            analysis_transactions = [
                row for row in normalized if row["_timestampMs"] >= cutoff
            ]
        else:
            analysis_transactions = normalized

        buy_values = [_decimal(row["amountUsd"]) for row in valid_buys]
        clean_buy_values = [value for value in buy_values if value is not None]
        median_buy = _median(clean_buy_values)
        average_buy = _average(clean_buy_values)
        matched_round_trips = _match_round_trips(analysis_transactions)
        if len(matched_round_trips) >= MIN_RELIABLE_ROUND_TRIPS:
            holding_minutes = [row["holdingMinutes"] for row in matched_round_trips]
            median_holding = _median(holding_minutes)
            average_holding = _average(holding_minutes)
            fast_exit_ratio = Decimal(
                sum(row["firstExitMinutes"] <= Decimal("2") for row in matched_round_trips)
            ) / Decimal(len(matched_round_trips))
            holding_status = "OK"
        else:
            median_holding = None
            average_holding = None
            fast_exit_ratio = None
            holding_status = "INSUFFICIENT_RELIABLE_PAIRS"

        followability = classify_followability(
            recent_buy_count=len(valid_buys),
            median_buy_usd=median_buy,
            average_buy_usd=average_buy,
            median_holding_minutes=median_holding,
            very_fast_exit_ratio=fast_exit_ratio,
            activity_status=str(profile.get("activityStatus") or "UNKNOWN"),
        )
        recommendation = classify_recommendation(
            tier=str(profile.get("tier") or "WATCH"),
            followability=followability,
            seven_day_pnl=_decimal(profile.get("sevenDayRealizedPnl")),
            profile_average_buy_usd=_decimal(profile.get("averageBuyValueUsd")),
            recent_average_buy_usd=average_buy,
        )
        reason = build_reason(
            profile=profile,
            recent_buy_count=len(valid_buys),
            average_buy_usd=average_buy,
            median_holding_minutes=median_holding,
            very_fast_exit_ratio=fast_exit_ratio,
            followability=followability,
            recommendation=recommendation,
        )
        result = {
            "rank": _integer(profile.get("rank")) or len(results) + 1,
            "wallet": wallet,
            "tier": str(profile.get("tier") or "WATCH"),
            "profitableTokens": _integer(profile.get("profitableTokens")) or 0,
            "sevenDayRealizedPnl": _decimal_string(
                _decimal(profile.get("sevenDayRealizedPnl"))
            ),
            "sevenDayWinRate": _decimal_string(
                _decimal(profile.get("sevenDayWinRate"))
            ),
            "sevenDayBuyCount": _integer(profile.get("sevenDayBuyCount")),
            "averageBuyValueUsd": _decimal_string(
                _decimal(profile.get("averageBuyValueUsd"))
            ),
            "recentBuyCount": len(valid_buys),
            "medianBuyUsd": _decimal_string(median_buy),
            "averageBuyUsd": _decimal_string(average_buy),
            "medianHoldingTime": _decimal_string(median_holding),
            "averageHoldingTime": _decimal_string(average_holding),
            "veryFastExitRatio": _decimal_string(fast_exit_ratio),
            "followability": followability,
            "recommendation": recommendation,
            "reason": reason,
            "transactionsRead": len(normalized),
            "pagesRead": pages_read,
            "reliableRoundTrips": len(matched_round_trips),
            "holdingMetricsStatus": holding_status,
            "transactionFetchStatus": fetch_status,
        }
        results.append(result)
        wallet_payloads.append(
            {
                "wallet": wallet,
                "rank": result["rank"],
                "fetchStatus": fetch_status,
                "pagesRead": pages_read,
                "transactionsRead": len(normalized),
                "recentBuyCount": len(valid_buys),
                "reliableRoundTrips": len(matched_round_trips),
                "holdingMetricsStatus": holding_status,
                "roundTrips": [
                    {
                        "token": row["token"],
                        "buyTimestamp": _timestamp_to_iso(row["buyTimestampMs"]),
                        "exitTimestamp": _timestamp_to_iso(row["exitTimestampMs"]),
                        "holdingMinutes": _decimal_string(row["holdingMinutes"]),
                        "firstExitMinutes": _decimal_string(row["firstExitMinutes"]),
                    }
                    for row in matched_round_trips
                ],
                "transactions": [_public_transaction(row) for row in analysis_transactions],
            }
        )

    JsonStorage.write_json(
        storage.data_dir / "v1_2_transactions.json",
        {
            "generatedAt": _format_time(generated_time),
            "chainIndex": str(chain_index),
            "windowBegin": _format_time(window_begin),
            "windowEnd": _format_time(window_end),
            "endpoint": client.PORTFOLIO_DEX_HISTORY_PATH,
            "transactionHashSupport": "UNSUPPORTED",
            "wallets": wallet_payloads,
            "errors": errors,
        },
    )
    _write_csv(storage.reports_dir / "v1_2_top10.csv", results)
    _write_markdown(
        storage.reports_dir / "v1_2_top10.md",
        results,
        _format_time(generated_time),
    )

    followability_counts = Counter(row["followability"] for row in results)
    recommendation_counts = Counter(row["recommendation"] for row in results)
    availability = {
        "recentBuyCount": sum(row["transactionFetchStatus"] == "OK" for row in results),
        "medianBuyUsd": sum(row["medianBuyUsd"] is not None for row in results),
        "averageBuyUsd": sum(row["averageBuyUsd"] is not None for row in results),
        "medianHoldingTime": sum(row["medianHoldingTime"] is not None for row in results),
        "averageHoldingTime": sum(row["averageHoldingTime"] is not None for row in results),
        "veryFastExitRatio": sum(
            row["veryFastExitRatio"] is not None for row in results
        ),
        "txHash": 0,
    }
    manual_top3 = sorted(
        results,
        key=lambda row: (
            RECOMMENDATION_ORDER[row["recommendation"]],
            FOLLOWABILITY_ORDER[row["followability"]],
            row["rank"],
        ),
    )[:3]
    return {
        "generatedAt": _format_time(generated_time),
        "chainIndex": str(chain_index),
        "portfolioChainSupported": True,
        "walletsRequested": len(ranked_profiles),
        "walletsAnalyzed": len(results),
        "transactionRequestsSucceeded": sum(
            row["transactionFetchStatus"] == "OK" for row in results
        ),
        "transactionRequestsFailed": sum(
            row["transactionFetchStatus"] != "OK" for row in results
        ),
        "transactionCounts": [
            {
                "rank": row["rank"],
                "wallet": row["wallet"],
                "transactionsRead": row["transactionsRead"],
                "pagesRead": row["pagesRead"],
                "recentBuyCount": row["recentBuyCount"],
                "reliableRoundTrips": row["reliableRoundTrips"],
            }
            for row in results
        ],
        "fieldAvailability": availability,
        "followabilityDistribution": {
            name: followability_counts[name] for name in ("A", "B", "C", "D", "UNKNOWN")
        },
        "recommendationDistribution": {
            name: recommendation_counts[name]
            for name in ("STRONG_FOLLOW", "FOLLOW", "WATCH", "AVOID")
        },
        "errors": errors,
        "top10": [_summary_result(row) for row in results],
        "manualTop3": [_summary_result(row) for row in manual_top3],
    }


def classify_followability(
    *,
    recent_buy_count: int,
    median_buy_usd: Decimal | None,
    average_buy_usd: Decimal | None,
    median_holding_minutes: Decimal | None,
    very_fast_exit_ratio: Decimal | None,
    activity_status: str,
) -> str:
    if (
        recent_buy_count <= 0
        or median_buy_usd is None
        or average_buy_usd is None
        or median_holding_minutes is None
        or very_fast_exit_ratio is None
    ):
        return "UNKNOWN"
    if very_fast_exit_ratio >= Decimal("0.60") or median_holding_minutes < Decimal("2"):
        return "D"
    if (
        average_buy_usd > Decimal("2000")
        or median_buy_usd > Decimal("2000")
        or median_holding_minutes < Decimal("5")
        or very_fast_exit_ratio >= Decimal("0.30")
    ):
        return "C"
    active = activity_status in {"ACTIVE", "RECENT"}
    if (
        active
        and Decimal("20") <= median_buy_usd <= Decimal("500")
        and Decimal("20") <= average_buy_usd <= Decimal("500")
        and median_holding_minutes >= Decimal("15")
        and very_fast_exit_ratio <= Decimal("0.20")
    ):
        return "A"
    if (
        active
        and median_buy_usd <= Decimal("1000")
        and average_buy_usd <= Decimal("1000")
        and median_holding_minutes >= Decimal("5")
        and very_fast_exit_ratio < Decimal("0.50")
    ):
        return "B"
    return "C"


def classify_recommendation(
    *,
    tier: str,
    followability: str,
    seven_day_pnl: Decimal | None,
    profile_average_buy_usd: Decimal | None,
    recent_average_buy_usd: Decimal | None,
) -> str:
    if seven_day_pnl is not None and seven_day_pnl < 0:
        return "AVOID"
    if followability == "D":
        return "AVOID"
    if (
        profile_average_buy_usd is not None
        and profile_average_buy_usd > Decimal("2000")
    ) or (
        recent_average_buy_usd is not None
        and recent_average_buy_usd > Decimal("2000")
    ):
        return "AVOID"
    if tier == "TIER_A" and followability == "A" and seven_day_pnl is not None and seven_day_pnl > 0:
        return "STRONG_FOLLOW"
    if tier in {"TIER_A", "TIER_B"} and followability in {"A", "B"}:
        return "FOLLOW"
    return "WATCH"


def build_reason(
    *,
    profile: dict[str, Any],
    recent_buy_count: int,
    average_buy_usd: Decimal | None,
    median_holding_minutes: Decimal | None,
    very_fast_exit_ratio: Decimal | None,
    followability: str,
    recommendation: str,
) -> str:
    if followability == "UNKNOWN":
        return (
            f"已读取 {recent_buy_count} 笔有效买入，但可靠完整买卖闭环不足，"
            "暂不能判断持仓节奏，建议人工观察。"
        )
    if recommendation == "AVOID":
        if average_buy_usd is not None and average_buy_usd > Decimal("2000"):
            return "近期平均单笔仓位远高于小资金目标，当前复制资金压力较大。"
        if followability == "D":
            return "多数可靠闭环退出过快，普通跟单难以复制其执行速度。"
        return "最近 7 天已实现 PNL 为负，当前不列入跟随候选。"
    amount_text = "N/A" if average_buy_usd is None else f"${average_buy_usd:.2f}"
    hold_text = (
        "N/A" if median_holding_minutes is None else f"{median_holding_minutes:.2f} 分钟"
    )
    fast_text = (
        "N/A" if very_fast_exit_ratio is None else f"{very_fast_exit_ratio * 100:.1f}%"
    )
    return (
        f"命中 {profile.get('profitableTokens', 0)} 个热门 Token，近期平均买入 {amount_text}，"
        f"可靠闭环中位持仓 {hold_text}，2 分钟内退出占比 {fast_text}。"
    )


def _fetch_recent_rows(
    client: OkxClient,
    chain_index: int,
    wallet: str,
    begin_ms: int,
    end_ms: int,
) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    while pages < MAX_PAGES:
        page, next_cursor = client.get_address_dex_history(
            chain_index,
            wallet,
            begin=begin_ms,
            end=end_ms,
            transaction_types="1,2",
            limit=PAGE_SIZE,
            cursor=cursor,
        )
        pages += 1
        rows.extend(page)
        if sum(_raw_valid_buy(row) for row in rows) >= TARGET_BUYS:
            break
        if not next_cursor or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return rows, pages


def _normalize_transaction(wallet: str, row: dict[str, Any]) -> dict[str, Any] | None:
    transaction_type = str(row.get("type") or "")
    if transaction_type not in {BUY, SELL}:
        return None
    timestamp_ms = _integer(row.get("time"))
    if timestamp_ms is None or timestamp_ms < 0:
        return None
    token_address = str(row.get("tokenContractAddress") or "").strip().lower()
    token_symbol = str(row.get("tokenSymbol") or "").strip()
    token = token_symbol or token_address
    return {
        "wallet": wallet,
        "token": token,
        "tokenAddress": token_address or None,
        "timestamp": _timestamp_to_iso(timestamp_ms),
        "side": "BUY" if transaction_type == BUY else "SELL",
        "amountUsd": _decimal_string(_positive_decimal(row.get("valueUsd"))),
        "tokenAmount": _decimal_string(_positive_decimal(row.get("amount"))),
        "price": _decimal_string(_positive_decimal(row.get("price"))),
        # The official dex-history schema does not expose a transaction hash.
        "txHash": None,
        "_timestampMs": timestamp_ms,
    }


def _raw_valid_buy(row: dict[str, Any]) -> bool:
    return (
        str(row.get("type") or "") == BUY
        and _positive_decimal(row.get("valueUsd")) is not None
        and _integer(row.get("time")) is not None
        and bool(str(row.get("tokenContractAddress") or "").strip())
    )


def _valid_buy(row: dict[str, Any]) -> bool:
    return (
        row["side"] == "BUY"
        and row["amountUsd"] is not None
        and row["tokenAddress"] is not None
    )


def _match_round_trips(transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_token: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in transactions:
        if row["tokenAddress"] and row["tokenAmount"] is not None:
            by_token[row["tokenAddress"]].append(row)

    matches: list[dict[str, Any]] = []
    for token_rows in by_token.values():
        token_rows.sort(key=lambda row: row["_timestampMs"])
        index = 0
        while index < len(token_rows):
            buy = token_rows[index]
            if buy["side"] != "BUY":
                index += 1
                continue
            # A preceding BUY means this is an add-on position. Do not pretend
            # that the later sells can be assigned to either buy independently.
            if index > 0 and token_rows[index - 1]["side"] == "BUY":
                index += 1
                continue
            next_buy = index + 1
            sells: list[dict[str, Any]] = []
            while next_buy < len(token_rows) and token_rows[next_buy]["side"] != "BUY":
                sells.append(token_rows[next_buy])
                next_buy += 1
            buy_amount = _decimal(buy["tokenAmount"])
            sell_amounts = [_decimal(row["tokenAmount"]) for row in sells]
            if buy_amount is not None and buy_amount > 0 and sells and all(
                value is not None and value > 0 for value in sell_amounts
            ):
                total_sell = sum((value for value in sell_amounts if value is not None), Decimal("0"))
                difference = abs(total_sell - buy_amount) / buy_amount
                first_exit = Decimal(
                    sells[0]["_timestampMs"] - buy["_timestampMs"]
                ) / Decimal("60000")
                holding = Decimal(
                    sells[-1]["_timestampMs"] - buy["_timestampMs"]
                ) / Decimal("60000")
                if (
                    difference <= AMOUNT_MATCH_TOLERANCE
                    and first_exit >= 0
                    and holding >= 0
                ):
                    matches.append(
                        {
                            "token": buy["token"],
                            "buyTimestampMs": buy["_timestampMs"],
                            "exitTimestampMs": sells[-1]["_timestampMs"],
                            "holdingMinutes": holding,
                            "firstExitMinutes": first_exit,
                        }
                    )
            index = max(next_buy, index + 1)
    return matches


def _write_csv(path: Path, results: list[dict[str, Any]]) -> None:
    output = io.StringIO(newline="")
    fieldnames = [
        "rank",
        "wallet",
        "tier",
        "profitable_tokens",
        "7d_realized_pnl",
        "7d_win_rate",
        "7d_buy_count",
        "avg_buy_value_usd",
        "recent_buy_count",
        "median_buy_usd",
        "average_buy_usd",
        "median_holding_time",
        "average_holding_time",
        "very_fast_exit_ratio",
        "followability",
        "recommendation",
    ]
    writer = csv.DictWriter(output, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for row in results:
        writer.writerow(
            {
                "rank": row["rank"],
                "wallet": row["wallet"],
                "tier": row["tier"],
                "profitable_tokens": row["profitableTokens"],
                "7d_realized_pnl": _number(row["sevenDayRealizedPnl"]),
                "7d_win_rate": _number(row["sevenDayWinRate"]),
                "7d_buy_count": _blank(row["sevenDayBuyCount"]),
                "avg_buy_value_usd": _number(row["averageBuyValueUsd"]),
                "recent_buy_count": row["recentBuyCount"],
                "median_buy_usd": _rounded(row["medianBuyUsd"]),
                "average_buy_usd": _rounded(row["averageBuyUsd"]),
                "median_holding_time": _rounded(row["medianHoldingTime"]),
                "average_holding_time": _rounded(row["averageHoldingTime"]),
                "very_fast_exit_ratio": _rounded(row["veryFastExitRatio"], places="0.0000"),
                "followability": row["followability"],
                "recommendation": row["recommendation"],
            }
        )
    JsonStorage.write_text(path, output.getvalue())


def _write_markdown(path: Path, results: list[dict[str, Any]], generated_at: str) -> None:
    lines = ["# V1.2 Top 10 Followability", "", f"Generated at: {generated_at}", ""]
    if not results:
        lines.extend(["No V1.1 wallet is available for analysis.", ""])
    for row in results:
        lines.extend(
            [
                f"## Rank {row['rank']}",
                "",
                f"- Wallet: `{row['wallet']}`",
                f"- Tier: {row['tier']}",
                f"- Profitable Tokens: {row['profitableTokens']}",
                f"- 7D Realized PNL: {_display_money(row['sevenDayRealizedPnl'])}",
                f"- 7D Win Rate: {_display_percent(row['sevenDayWinRate'])}",
                f"- Profile Avg Buy: {_display_money(row['averageBuyValueUsd'])}",
                f"- Recent Valid Buys: {row['recentBuyCount']}",
                f"- Recent Median / Average Buy: {_display_money(row['medianBuyUsd'])} / {_display_money(row['averageBuyUsd'])}",
                f"- Median / Average Hold: {_display_minutes(row['medianHoldingTime'])} / {_display_minutes(row['averageHoldingTime'])}",
                f"- Very Fast Exit Ratio: {_display_ratio(row['veryFastExitRatio'])}",
                f"- Reliable Round Trips: {row['reliableRoundTrips']}",
                f"- Followability: {row['followability']}",
                f"- Recommendation: {row['recommendation']}",
                f"- Reason: {row['reason']}",
                "",
            ]
        )
    JsonStorage.write_text(path, "\n".join(lines))


def _public_transaction(row: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if not key.startswith("_")}


def _summary_result(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank": row["rank"],
        "wallet": row["wallet"],
        "tier": row["tier"],
        "profitableTokens": row["profitableTokens"],
        "sevenDayRealizedPnl": row["sevenDayRealizedPnl"],
        "sevenDayWinRate": row["sevenDayWinRate"],
        "averageBuyValueUsd": row["averageBuyValueUsd"],
        "recentBuyCount": row["recentBuyCount"],
        "medianBuyUsd": row["medianBuyUsd"],
        "averageBuyUsd": row["averageBuyUsd"],
        "medianHoldingTime": row["medianHoldingTime"],
        "averageHoldingTime": row["averageHoldingTime"],
        "veryFastExitRatio": row["veryFastExitRatio"],
        "reliableRoundTrips": row["reliableRoundTrips"],
        "followability": row["followability"],
        "recommendation": row["recommendation"],
        "reason": row["reason"],
    }


def _median(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / Decimal("2")


def _average(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values, Decimal("0")) / Decimal(len(values))


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _positive_decimal(value: Any) -> Decimal | None:
    parsed = _decimal(value)
    return parsed if parsed is not None and parsed > 0 else None


def _integer(value: Any) -> int | None:
    parsed = _decimal(value)
    if parsed is None or parsed != parsed.to_integral_value():
        return None
    return int(parsed)


def _decimal_string(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _number(value: Any) -> str:
    parsed = _decimal(value)
    return "" if parsed is None else format(parsed, "f")


def _rounded(value: Any, *, places: str = "0.01") -> str:
    parsed = _decimal(value)
    if parsed is None:
        return ""
    return format(parsed.quantize(Decimal(places), rounding=ROUND_HALF_UP), "f")


def _blank(value: Any) -> Any:
    return "" if value is None else value


def _timestamp_to_iso(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _format_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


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


def _display_minutes(value: Any) -> str:
    parsed = _decimal(value)
    return "N/A" if parsed is None else f"{parsed:.2f} min"


def _display_ratio(value: Any) -> str:
    parsed = _decimal(value)
    return "N/A" if parsed is None else f"{parsed * 100:.2f}%"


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


def _error_record(wallet: str, exc: OkxClientError, status: str) -> dict[str, Any]:
    return {
        "wallet": wallet,
        "operation": "dex-history",
        "status": status,
        "endpoint": exc.endpoint,
        "code": exc.code,
        "httpStatus": exc.http_status,
        "message": str(exc),
    }
