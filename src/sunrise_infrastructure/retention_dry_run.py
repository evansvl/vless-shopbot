"""`python -m sunrise_infrastructure.retention_dry_run`: the old command of the retention check.

Row 3.9 renamed the package to `vless_shopbot_infrastructure`. This wrapper says so on stderr
and runs the new command with the same arguments, so the instruction of an earlier README keeps
working.
"""

from __future__ import annotations

import sys

NEW_COMMAND = "python -m vless_shopbot_infrastructure.retention_dry_run"


def main(argv: list[str] | None = None) -> None:
    from vless_shopbot_infrastructure import retention_dry_run

    print(f"Команда переименована, теперь: {NEW_COMMAND}", file=sys.stderr)
    retention_dry_run.main(argv)


if __name__ == "__main__":
    main()
