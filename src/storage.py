"""Atomic JSON persistence for the V1 scanner."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class JsonStorage:
    def __init__(self, project_root: Path) -> None:
        self.project_root = project_root
        self.data_dir = project_root / "data"
        self.reports_dir = project_root / "reports"
        self.tokens_path = self.data_dir / "tokens.json"
        self.token_wallets_path = self.data_dir / "token_wallets.json"

    def initialize(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        if not self.tokens_path.exists():
            self.write_json(self.tokens_path, [])
        if not self.token_wallets_path.exists():
            self.write_json(self.token_wallets_path, {})

    def load_tokens(self) -> list[dict[str, Any]]:
        value = self.read_json(self.tokens_path, [])
        if not isinstance(value, list):
            raise ValueError(f"{self.tokens_path} must contain a JSON list")
        return [item for item in value if isinstance(item, dict)]

    def save_tokens(self, tokens: list[dict[str, Any]]) -> None:
        self.write_json(self.tokens_path, tokens)

    def load_token_wallets(self) -> dict[str, dict[str, Any]]:
        value = self.read_json(self.token_wallets_path, {})
        if not isinstance(value, dict):
            raise ValueError(f"{self.token_wallets_path} must contain a JSON object")
        return {
            str(key).lower(): item
            for key, item in value.items()
            if isinstance(item, dict)
        }

    def save_token_wallets(self, token_wallets: dict[str, dict[str, Any]]) -> None:
        self.write_json(self.token_wallets_path, token_wallets)

    @staticmethod
    def read_json(path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON in {path}: {exc}") from exc

    @staticmethod
    def write_json(path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                newline="\n",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_name = handle.name
                json.dump(value, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, path)
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)

    @staticmethod
    def write_text(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                newline="",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary_name = handle.name
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_name, path)
        finally:
            if temporary_name and os.path.exists(temporary_name):
                os.unlink(temporary_name)
