"""Allow running `python -m study_folio`."""

from __future__ import annotations

from .ledger import main

if __name__ == "__main__":
    raise SystemExit(main())
