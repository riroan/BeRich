"""Every fill as a CSV file, for a spreadsheet or a tax return."""

import csv
import io

from src.analytics.tax import settlement_date

COLUMNS = (
    "Time (KST)", "Settles", "Symbol", "Market", "Side", "Quantity", "Price",
    "Amount", "Currency", "Realized P&L", "Reason", "Order",
)


def _text(value) -> str:
    """A spreadsheet runs a cell that starts like a formula."""
    text = str(value or "")
    return f"'{text}" if text[:1] in tuple("=+-@\t\r") else text


def trades_csv(fills: list[dict]) -> str:
    """Oldest first, one row for each fill. Fees are not recorded."""
    out = io.StringIO()
    # Excel takes a file without this mark for the local code page
    out.write("\ufeff")
    rows = csv.writer(out)
    rows.writerow(COLUMNS)
    for fill in sorted(fills, key=lambda f: str(f.get("timestamp") or "")):
        market = str(fill.get("market") or "").upper()
        when = str(fill.get("timestamp") or "")
        quantity, price, pnl = fill.get("quantity") or 0, fill.get("price") or 0, fill.get("pnl")
        rows.writerow([
            when[:19].replace("T", " "),
            # A US sale counts for the year it settles in
            "" if market == "KRX" else settlement_date(when) or "",
            _text(fill.get("symbol")), market, str(fill.get("side") or "").upper(),
            quantity, f"{price:.10g}", f"{quantity * price:.2f}",
            "KRW" if market == "KRX" else "USD",
            "" if pnl is None else f"{pnl:.2f}",
            _text(fill.get("reason")), _text(fill.get("order_id")),
        ])
    return out.getvalue()
