"""Build the CLI command used by the local web console."""

from __future__ import annotations

from typing import Sequence


def cli_command(arguments: Sequence[str], executable: str) -> list[str]:
    return [executable, "-m", "babanongchang.cli", *arguments]
