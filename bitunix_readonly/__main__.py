"""Print balance, open positions and open limit orders.

Usage:  python -m bitunix_readonly [SYMBOL]
"""

import json
import sys

from .client import BitunixAPIError, BitunixConfigError, BitunixReadOnlyClient


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    symbol = argv[0] if argv else None
    try:
        client = BitunixReadOnlyClient.from_env()
        result = {
            "account": client.get_account(),
            "positions": client.get_pending_positions(symbol),
            "limit_orders": client.get_pending_orders(symbol),
        }
    except (BitunixConfigError, BitunixAPIError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
