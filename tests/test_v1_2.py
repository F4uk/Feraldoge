from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from src.followability import (
    classify_followability,
    classify_recommendation,
    run_v1_2,
)
from src.storage import JsonStorage


class FakeDexHistoryClient:
    PORTFOLIO_SUPPORTED_CHAIN_PATH = "/portfolio/supported"
    PORTFOLIO_DEX_HISTORY_PATH = "/portfolio/dex-history"

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.wallets_requested: list[str] = []

    def get_portfolio_supported_chains(self):
        return [{"chainIndex": "4663", "chainName": "Robinhood"}]

    def get_address_dex_history(
        self,
        chain_index,
        wallet,
        *,
        begin,
        end,
        transaction_types="1,2",
        limit=100,
        cursor=None,
    ):
        self.wallets_requested.append(wallet)
        rows = []
        base = self.now - timedelta(days=1)
        for index in range(6):
            token = f"0x{index + 1:040x}"
            bought_at = base + timedelta(hours=index * 2)
            sold_at = bought_at + timedelta(minutes=20)
            amount = str(100 + index)
            rows.extend(
                [
                    {
                        "type": "2",
                        "chainIndex": "4663",
                        "tokenContractAddress": token,
                        "tokenSymbol": f"T{index}",
                        "valueUsd": amount,
                        "amount": amount,
                        "price": "1",
                        "marketCap": "100000",
                        "pnlUsd": "1",
                        "time": str(int(sold_at.timestamp() * 1000)),
                    },
                    {
                        "type": "1",
                        "chainIndex": "4663",
                        "tokenContractAddress": token,
                        "tokenSymbol": f"T{index}",
                        "valueUsd": amount,
                        "amount": amount,
                        "price": "1",
                        "marketCap": "100000",
                        "pnlUsd": "0",
                        "time": str(int(bought_at.timestamp() * 1000)),
                    },
                ]
            )
        rows.sort(key=lambda row: int(row["time"]), reverse=True)
        return rows, None


class FollowabilityTests(unittest.TestCase):
    def test_top_ten_only_and_preserves_prior_reports(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            storage = JsonStorage(root)
            storage.initialize()
            prior_files = {
                storage.reports_dir / "top100_wallets.csv": "ORIGINAL_V1_CSV\n",
                storage.reports_dir / "latest.md": "ORIGINAL_V1_MD\n",
                storage.reports_dir / "v1_1_wallets.csv": "ORIGINAL_V11_CSV\n",
                storage.reports_dir / "v1_1_top20.md": "ORIGINAL_V11_MD\n",
            }
            for path, content in prior_files.items():
                storage.write_text(path, content)
            profiles = [
                {
                    "rank": index,
                    "wallet": f"0x{index:040x}",
                    "tier": "TIER_A" if index == 1 else "TIER_B",
                    "profitableTokens": 5,
                    "sevenDayRealizedPnl": "100",
                    "sevenDayWinRate": "65",
                    "sevenDayBuyCount": 20,
                    "averageBuyValueUsd": "100",
                    "activityStatus": "ACTIVE",
                }
                for index in range(1, 13)
            ]
            profile_payload = {"profiles": profiles}
            JsonStorage.write_json(storage.data_dir / "v1_1_profiles.json", profile_payload)
            original_profiles = (storage.data_dir / "v1_1_profiles.json").read_text(
                encoding="utf-8"
            )
            now = datetime(2026, 8, 31, 12, tzinfo=timezone.utc)
            client = FakeDexHistoryClient(now)

            summary = run_v1_2(root, client, 4663, now=lambda: now)

            self.assertEqual(summary["walletsRequested"], 10)
            self.assertEqual(summary["walletsAnalyzed"], 10)
            self.assertEqual(len(client.wallets_requested), 10)
            self.assertEqual(summary["followabilityDistribution"]["A"], 10)
            self.assertEqual(summary["recommendationDistribution"]["STRONG_FOLLOW"], 1)
            self.assertEqual(summary["recommendationDistribution"]["FOLLOW"], 9)
            for path, content in prior_files.items():
                self.assertEqual(path.read_text(encoding="utf-8"), content)
            self.assertEqual(
                (storage.data_dir / "v1_1_profiles.json").read_text(encoding="utf-8"),
                original_profiles,
            )
            with (storage.reports_dir / "v1_2_top10.csv").open(
                encoding="utf-8", newline=""
            ) as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 10)
            self.assertEqual(rows[0]["followability"], "A")
            self.assertEqual(rows[0]["median_holding_time"], "20.00")
            payload = json.loads(
                (storage.data_dir / "v1_2_transactions.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(len(payload["wallets"]), 10)
            self.assertTrue(
                all(
                    transaction["txHash"] is None
                    for wallet in payload["wallets"]
                    for transaction in wallet["transactions"]
                )
            )

    def test_unknown_when_round_trip_metrics_are_missing(self) -> None:
        self.assertEqual(
            classify_followability(
                recent_buy_count=20,
                median_buy_usd=Decimal("100"),
                average_buy_usd=Decimal("120"),
                median_holding_minutes=None,
                very_fast_exit_ratio=None,
                activity_status="ACTIVE",
            ),
            "UNKNOWN",
        )
        self.assertEqual(
            classify_recommendation(
                tier="TIER_A",
                followability="UNKNOWN",
                seven_day_pnl=Decimal("100"),
                profile_average_buy_usd=Decimal("100"),
                recent_average_buy_usd=Decimal("120"),
            ),
            "WATCH",
        )


if __name__ == "__main__":
    unittest.main()
