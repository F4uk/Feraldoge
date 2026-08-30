from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.storage import JsonStorage
from src.wallet_profiler import run_v1_1


class FakePortfolioClient:
    PORTFOLIO_SUPPORTED_CHAIN_PATH = "/portfolio/supported"

    def __init__(self, now: datetime, wallets: list[str]) -> None:
        self.now = now
        self.wallets = wallets

    def get_portfolio_supported_chains(self):
        return [{"chainIndex": "4663", "chainName": "Robinhood"}]

    def get_portfolio_overview(self, chain_index, wallet, *, time_frame=3):
        index = self.wallets.index(wallet)
        rows = [
            ("100", "65", "20", "10", "100"),
            ("50", "55", "12", "8", "800"),
            ("25", "", "11", "5", "80"),
            ("-10", "90", "50", "50", "100"),
        ]
        pnl, win_rate, buys, sells, average_buy = rows[index]
        return {
            "realizedPnlUsd": pnl,
            "winRate": win_rate,
            "buyTxCount": buys,
            "sellTxCount": sells,
            "avgBuyValueUsd": average_buy,
            "buyTxVolume": "1000",
            "sellTxVolume": "900",
            "tokenCountByPnlPercent": {
                "over500Percent": "1",
                "zeroTo500Percent": "2",
                "zeroToMinus50Percent": "3",
                "overMinus50Percent": "4",
            },
        }

    def get_address_recent_pnl(self, chain_index, wallet, *, limit=1):
        timestamp = int((self.now - timedelta(hours=2)).timestamp() * 1000)
        return [{"lastActiveTimestamp": str(timestamp)}]


class WalletProfilerTests(unittest.TestCase):
    def test_profiles_sort_and_preserve_v1_reports(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            storage = JsonStorage(root)
            storage.initialize()
            storage.write_text(storage.reports_dir / "top100_wallets.csv", "ORIGINAL_CSV\n")
            storage.write_text(storage.reports_dir / "latest.md", "ORIGINAL_MD\n")
            wallets = [f"0x{number:040x}" for number in range(101, 105)]
            token_wallets = {}
            for token_number in range(1, 5):
                token_address = f"0x{token_number:040x}"
                present_wallets = wallets if token_number <= 3 else wallets[:1]
                token_wallets[token_address] = {
                    "tokenAddress": token_address,
                    "symbol": f"T{token_number}",
                    "wallets": [
                        {"walletAddress": wallet, "realizedPnl": "10"}
                        for wallet in present_wallets
                    ],
                }
            storage.save_token_wallets(token_wallets)
            now = datetime(2026, 8, 31, tzinfo=timezone.utc)
            summary = run_v1_1(
                root,
                FakePortfolioClient(now, wallets),
                4663,
                3,
                now=lambda: now,
            )

            self.assertEqual(summary["inputCandidates"], 4)
            self.assertEqual(summary["tierA"], 1)
            self.assertEqual(summary["tierB"], 1)
            self.assertEqual(summary["watch"], 1)
            self.assertEqual(summary["lowPriority"], 1)
            self.assertEqual(
                (storage.reports_dir / "top100_wallets.csv").read_text(encoding="utf-8"),
                "ORIGINAL_CSV\n",
            )
            self.assertEqual(
                (storage.reports_dir / "latest.md").read_text(encoding="utf-8"),
                "ORIGINAL_MD\n",
            )
            with (storage.reports_dir / "v1_1_wallets.csv").open(
                encoding="utf-8", newline=""
            ) as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["tier"] for row in rows], ["TIER_A", "TIER_B", "WATCH", "LOW_PRIORITY"])
            self.assertEqual(rows[0]["7d_token_count"], "10")
            payload = json.loads(
                (storage.data_dir / "v1_1_profiles.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(payload["profiles"]), 4)


if __name__ == "__main__":
    unittest.main()
