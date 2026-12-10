# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Write the checked-in caller contract snapshot from hopcopy.contract."""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from hopcopy.contract import declaration  # noqa: E402


def main():
    target = Path(__file__).with_name("caller_contract.json")
    target.write_text(json.dumps(declaration(), ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
