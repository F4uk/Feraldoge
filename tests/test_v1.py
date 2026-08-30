from __future__ import annotations

import csv
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.scanner import Scanner, ScannerConfig
from src.storage import JsonStorage


class FakeOkxClient:
    def __init__(self) -> None:
        self.top_trader_calls: list[str] = []

    def get_hot_tokens(self, chain_index: int, limit: int):
        return [
            {"tokenAddress": f"0x{number:040x}", "symbol": symbol, "marketCap": "1", "liquidity": "2"}
            for number, symbol in ((1, "AAA"), (2, "BBB"), (3, "CCC"))
        ]

    def get_top_traders(self, chain_index: int, token_address: str, limit: int):
        self.top_trader_calls.append(token_address)
        token_number = int(token_address, 16)
        return [
            {
                "tokenAddress": token_address,
                "walletAddress": "0x00000000000000000000000000000000000000ff",
                "realizedPnl": str(100 * token_number),
                "roi": None,
                "buyAmount": "10",
                "sellAmount": "10",
                "buyCount": None,
                "sellCount": None,
            },
            {
                "tokenAddress": token_address,
                "walletAddress": f"0x{token_number:040x}",
                "realizedPnl": "50",
                "roi": None,
                "buyAmount": None,
                "sellAmount": None,
                "buyCount": None,
                "sellCount": None,
            },
        ]


class ScannerV1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.storage = JsonStorage(self.root)
        self.config = ScannerConfig(4663, 5, 30, 100, 3, (30, 120))
        self.client = FakeOkxClient()
        self.current_time = datetime(2026, 8, 31, 0, 0, tzinfo=timezone.utc)
        self.scanner = Scanner(
            self.config,
            self.client,
            self.storage,
            now=lambda: self.current_time,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_scan_aggregate_report_and_delayed_rescans(self) -> None:
        summary = self.scanner.run_once()
        self.assertEqual(summary["hotTokensReceived"], 3)
        self.assertEqual(summary["topTraderTokensSucceeded"], 3)
        self.assertEqual(summary["uniqueWallets"], 4)
        self.assertEqual(summary["walletsInAtLeast3Tokens"], 1)
        self.assertEqual(len(self.client.top_trader_calls), 3)

        with (self.root / "reports" / "top100_wallets.csv").open(
            newline="", encoding="utf-8"
        ) as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["wallet"], "0x00000000000000000000000000000000000000ff")
        self.assertEqual(rows[0]["profitable_tokens"], "3")
        self.assertEqual(rows[0]["total_realized_pnl"], "600.00")

        self.scanner.run_once()
        self.assertEqual(len(self.client.top_trader_calls), 3, "initial scans must not repeat")

        self.current_time += timedelta(minutes=31)
        self.scanner.run_once()
        self.assertEqual(len(self.client.top_trader_calls), 6)

        self.current_time += timedelta(minutes=90)
        self.scanner.run_once()
        self.assertEqual(len(self.client.top_trader_calls), 9)

        token_wallets = self.storage.load_token_wallets()
        shared_wallet = token_wallets[f"0x{1:040x}"]["wallets"][1]
        self.assertEqual(shared_wallet["timesSeen"], 3)
        self.assertEqual(shared_wallet["scanDelaysMinutes"], [0, 30, 120])


if __name__ == "__main__":
    unittest.main()
