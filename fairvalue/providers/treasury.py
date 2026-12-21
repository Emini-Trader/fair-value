"""Interest-rate provider backed by the U.S. Treasury's own par yield curve.

Reads the Daily Treasury Par Yield Curve Rates CSV published (free, no API key)
on ``home.treasury.gov``. These are the constant-maturity Treasury (CMT) yields
that FRED republishes as its ``DGS*`` series -- same numbers, primary source --
so this is a drop-in replacement for :class:`~fairvalue.providers.fred.FredRateProvider`
for the curve-shaping slope. It exists because FRED's keyless ``fredgraph.csv``
endpoint started refusing scripted clients (Akamai "Access Denied", HTTP 403).

The CSV is served one calendar year per file, newest row first::

    Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr",...
    12/18/2026,4.31,4.35,4.44,4.42,4.52,4.61,4.74,...

Parsing and interpolation are pure and unit-tested; the HTTP fetch takes an
injectable ``opener`` so it can be tested without a network.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import urllib.request
from typing import Callable

from .base import RatePoint, interpolate_rate

#: Treasury par-curve column -> approximate tenor in days. The same knots as
#: :data:`~fairvalue.providers.fred.FRED_TENORS` (DGS1MO/3MO/6MO/1), so the
#: interpolated curve -- and every number built on it -- is unchanged.
TREASURY_TENORS: dict[str, float] = {
    "1 Mo": 30.0,
    "3 Mo": 91.0,
    "6 Mo": 182.0,
    "1 Yr": 365.0,
}

Opener = Callable[[str, float], "object"]

Row = tuple[dt.date, dict[str, float]]


def treasury_csv_url(year: int) -> str:
    """Build the keyless par-yield-curve CSV URL for one calendar year."""
    return (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all"
        f"?type=daily_treasury_yield_curve&field_tdr_date_value={year}&page&_format=csv"
    )


def parse_treasury_csv(text: str) -> list[Row]:
    """Parse the par-yield-curve CSV into ``(date, {column: percent})`` rows.

    Rows come back oldest first. Blank cells (a tenor not quoted that day) are
    left out of the row's dict; malformed lines are skipped.
    """
    rows: list[Row] = []
    for rec in csv.DictReader(io.StringIO(text)):
        try:
            day = dt.datetime.strptime((rec.get("Date") or "").strip(), "%m/%d/%Y").date()
        except ValueError:
            continue
        values: dict[str, float] = {}
        for col, raw in rec.items():
            if col is None or col == "Date" or raw is None:
                continue
            raw = raw.strip()
            if raw in ("", "N/A"):
                continue
            try:
                values[col.strip()] = float(raw)
            except ValueError:
                continue
        rows.append((day, values))
    rows.sort(key=lambda r: r[0])
    return rows


def _default_opener(url: str, timeout: float):
    return urllib.request.urlopen(url, timeout=timeout)  # pragma: no cover - network


class TreasuryRateProvider:
    """A :class:`~fairvalue.providers.base.RateProvider` backed by Treasury.gov.

    ``zero_rate(as_of, days)`` uses, per tenor, the most recent quote dated on
    or before ``as_of`` within ``lookback_days`` -- the same rule as
    :class:`~fairvalue.providers.fred.FredRateProvider`.

    ``cutoff`` (optional) additionally ignores quotes dated after it. The
    snapshot build sets it to the day before ``price_date``: FRED republished
    the Treasury curve one business day late, so the FRED-based snapshot always
    shaped with the curve from the session *before* the price date. Keeping
    that cutoff makes the switch of source leave every number unchanged, and it
    also makes reruns deterministic (a rerun later in the day can't pick up a
    curve published after the original run).
    """

    def __init__(
        self,
        tenors: dict[str, float] | None = None,
        *,
        opener: Opener = _default_opener,
        timeout: float = 30.0,
        lookback_days: int = 10,
        funding_spread: float = 0.0,
        cutoff: dt.date | None = None,
    ) -> None:
        self.tenors = tenors or dict(TREASURY_TENORS)
        self._opener = opener
        self._timeout = timeout
        self._lookback_days = lookback_days
        self.funding_spread = funding_spread
        self.cutoff = cutoff
        self._years: dict[int, list[Row]] = {}

    def _year_rows(self, year: int) -> list[Row]:
        if year not in self._years:
            with self._opener(treasury_csv_url(year), self._timeout) as resp:
                text = resp.read().decode("utf-8-sig")
            self._years[year] = parse_treasury_csv(text)
        return self._years[year]

    def curve(self, as_of: dt.date) -> list[RatePoint]:
        """Fetch the available tenor knots as ``(days, rate_decimal)`` points."""
        end = min(as_of, self.cutoff) if self.cutoff is not None else as_of
        start = end - dt.timedelta(days=self._lookback_days)
        rows: list[Row] = []
        for year in range(start.year, end.year + 1):  # spans New Year if needed
            rows.extend(self._year_rows(year))
        window = [r for r in rows if start <= r[0] <= end]
        points: list[RatePoint] = []
        for col, tenor_days in self.tenors.items():
            for _, values in reversed(window):  # newest first
                if col in values:
                    points.append((tenor_days, values[col] / 100.0))
                    break
        if not points:
            raise RuntimeError(f"Treasury.gov returned no usable rates as of {as_of}")
        return points

    def zero_rate(self, as_of: dt.date, days: float) -> float:
        """Interpolated annualised rate (decimal) for ``days`` as of ``as_of``."""
        return interpolate_rate(self.curve(as_of), days) + self.funding_spread
