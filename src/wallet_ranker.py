"""Cross-token wallet aggregation and report generation."""

from __future__ import annotations

import csv
import io
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from .storage import JsonStorage


def aggregate_wallets(
    token_wallets: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Count each wallet at most once for each token and keep exact Decimal totals."""

    aggregated: dict[str, dict[str, Any]] = {}
    for token_address, token_record in token_wallets.items():
        symbol = str(token_record.get("symbol") or token_address)
        wallets = token_record.get("wallets", [])
        if not isinstance(wallets, list):
            continue
        seen_for_token: set[str] = set()
        for item in wallets:
            if not isinstance(item, dict):
                continue
            wallet = str(item.get("walletAddress") or "").strip().lower()
            if not wallet or wallet in seen_for_token:
                continue
            try:
                pnl = Decimal(str(item.get("realizedPnl")))
            except (InvalidOperation, TypeError, ValueError):
                continue
            if not pnl.is_finite() or pnl <= 0:
                continue
            seen_for_token.add(wallet)
            record = aggregated.setdefault(
                wallet,
                {
                    "wallet": wallet,
                    "hotTokensAppeared": 0,
                    "profitableTokens": 0,
                    "totalRealizedPnl": Decimal("0"),
                    "averagePnlPerToken": Decimal("0"),
                    "tokens": [],
                },
            )
            record["hotTokensAppeared"] += 1
            record["profitableTokens"] += 1
            record["totalRealizedPnl"] += pnl
            record["tokens"].append(
                {"symbol": symbol, "tokenAddress": token_address.lower()}
            )

    rankings = list(aggregated.values())
    for record in rankings:
        if record["profitableTokens"]:
            record["averagePnlPerToken"] = (
                record["totalRealizedPnl"] / record["profitableTokens"]
            )
        record["tokens"].sort(key=lambda item: (item["symbol"].lower(), item["tokenAddress"]))
    rankings.sort(
        key=lambda item: (
            -item["profitableTokens"],
            -item["totalRealizedPnl"],
            -item["averagePnlPerToken"],
            item["wallet"],
        )
    )
    return rankings


def write_reports(
    reports_dir: Path,
    all_rankings: list[dict[str, Any]],
    min_profitable_tokens: int,
    generated_at: str,
) -> list[dict[str, Any]]:
    candidates = [
        row
        for row in all_rankings
        if row["profitableTokens"] >= min_profitable_tokens
    ][:100]
    _write_csv(reports_dir / "top100_wallets.csv", candidates)
    _write_markdown(
        reports_dir / "latest.md",
        candidates[:20],
        min_profitable_tokens,
        generated_at,
    )
    return candidates


def _write_csv(path: Path, candidates: list[dict[str, Any]]) -> None:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(
        [
            "rank",
            "wallet",
            "profitable_tokens",
            "total_realized_pnl",
            "average_pnl_per_token",
            "tokens",
        ]
    )
    for rank, row in enumerate(candidates, start=1):
        writer.writerow(
            [
                rank,
                row["wallet"],
                row["profitableTokens"],
                _money_number(row["totalRealizedPnl"]),
                _money_number(row["averagePnlPerToken"]),
                "; ".join(item["symbol"] for item in row["tokens"]),
            ]
        )
    JsonStorage.write_text(path, output.getvalue())


def _write_markdown(
    path: Path,
    top_twenty: list[dict[str, Any]],
    min_profitable_tokens: int,
    generated_at: str,
) -> None:
    lines = [
        "# Robinhood Chain Top Profitable Wallets",
        "",
        f"Generated at: {generated_at}",
        f"Filter: profitable tokens >= {min_profitable_tokens}",
        "",
    ]
    if not top_twenty:
        lines.extend(
            [
                "No wallet currently meets the filter. This is a valid result; no sample data was added.",
                "",
            ]
        )
    for rank, row in enumerate(top_twenty, start=1):
        lines.extend(
            [
                f"## Rank {rank}",
                "",
                f"Wallet: `{row['wallet']}`  ",
                f"Profitable Tokens: {row['profitableTokens']}  ",
                f"Total Realized PNL: {_money_markdown(row['totalRealizedPnl'])}  ",
                f"Average PNL: {_money_markdown(row['averagePnlPerToken'])}  ",
                "Tokens:",
                "",
            ]
        )
        lines.extend(f"- {item['symbol']}" for item in row["tokens"])
        lines.append("")
    JsonStorage.write_text(path, "\n".join(lines))


def _money_number(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _money_markdown(value: Decimal) -> str:
    sign = "+" if value >= 0 else "-"
    amount = abs(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{sign}${amount:,.2f}"
