"""At-most-once weekly CSV acquisition inside the existing serialized writer.

Run_Log is the durable ledger; local runner state is not an authority. A claim
consumes the week even if acquisition or publication later fails. This is not a
distributed lock: every publisher must use the workflow's concurrency group.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Callable

from .google_delivery import (
    MALAYSIA_TIMEZONE, RUN_LOG_HEADERS, WEEKLY_RESERVATION_PREFIX,
    _credentials, _parse_run_timestamp,
)


class WeeklyFallbackUnavailable(RuntimeError):
    """Known ineligible/consumed week: no bulk acquisition is allowed."""


class WeeklyFallbackStateError(RuntimeError):
    """Ledger state may be uncertain; do not retry or rewrite Run_Log."""


def week_key(now: datetime) -> str:
    if now.tzinfo is None:
        raise ValueError("Weekly fallback clock must include a timezone")
    year, week, _ = now.astimezone(MALAYSIA_TIMEZONE).isocalendar()
    return f"{year}-W{week:02d}"


def _read_ledger(service, spreadsheet_id: str) -> list[list]:
    api = service.spreadsheets()
    meta = api.get(spreadsheetId=spreadsheet_id,
                   fields="sheets(properties(title,gridProperties(rowCount,columnCount)))").execute()
    tabs = [s["properties"] for s in meta.get("sheets", [])
            if s["properties"]["title"] == "Run_Log"]
    if len(tabs) != 1:
        raise ValueError("Weekly fallback requires exactly one existing Run_Log")
    grid = tabs[0]["gridProperties"]
    # The existing normal log writer reads only A2:I1000. Reject larger grids
    # rather than silently ignoring a reservation it would not preserve.
    if grid.get("rowCount") != 1000 or grid.get("columnCount", 0) < 9:
        raise ValueError("Weekly fallback Run_Log is outside its verified bounds")
    matrix = api.values().get(spreadsheetId=spreadsheet_id,
                             range="'Run_Log'!A1:I1000",
                             valueRenderOption="UNFORMATTED_VALUE").execute().get("values", [])
    if not matrix or matrix[0] != RUN_LOG_HEADERS or len(matrix) > 1000:
        raise ValueError("Weekly fallback Run_Log header/bounds changed")
    rows = [RUN_LOG_HEADERS]
    ids = set()
    for raw in matrix[1:]:
        if not raw or all(value in (None, "") for value in raw):
            # values.update skips []/null, so explicit empty cells are needed
            # when the reservation shifts an interior blank row downward.
            rows.append([""] * 9)
            continue
        if len(raw) > 9:
            raise ValueError("Weekly fallback Run_Log row is too wide")
        row = list(raw) + [""] * (9 - len(raw))
        identity = row[0]
        started = _parse_run_timestamp(row[1])
        if not isinstance(identity, str) or not identity or identity in ids or started is None:
            raise ValueError("Weekly fallback Run_Log has invalid/duplicate identity or time")
        ids.add(identity)
        if identity.startswith(WEEKLY_RESERVATION_PREFIX):
            evidence = json.loads(row[8])
            key = week_key(started)
            if (identity != WEEKLY_RESERVATION_PREFIX + key or row[3] != "fallback_reserved"
                    or row[4] != "portwatch" or evidence.get("schema") != 1
                    or evidence.get("week") != key or not evidence.get("owner_run_id")
                    or not evidence.get("github_run_id")):
                raise ValueError("Weekly fallback reservation is malformed")
        rows.append(row)
    while rows and all(value == "" for value in rows[-1]):
        rows.pop()
    return rows


class WeeklyFallbackGate:
    def __init__(self, owner_run_id: str, *, automatic: bool,
                 clock: Callable[[], datetime] | None = None,
                 service=None, spreadsheet_id: str | None = None):
        self.owner_run_id = owner_run_id
        self.automatic = automatic
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.service = service
        self.spreadsheet_id = spreadsheet_id
        self._authorized = False
        self._error: RuntimeError | None = None
        self.reservation_id: str | None = None

    def authorize(self) -> str:
        if self._error is not None:
            raise self._error
        if self._authorized:
            return self.reservation_id
        try:
            return self._reserve()
        except (WeeklyFallbackUnavailable, WeeklyFallbackStateError) as error:
            self._error = error
            raise
        except Exception as error:
            self._error = WeeklyFallbackStateError(
                f"Weekly fallback reservation uncertain or invalid; no acquisition; "
                f"do not retry or rewrite Run_Log: {error}")
            raise self._error from error

    def _reserve(self) -> str:
        now = self.clock()  # One wall-clock Malaysia week for this reservation.
        key = week_key(now)
        local = now.astimezone(MALAYSIA_TIMEZONE)
        if self.automatic and local.weekday() < 3:
            raise WeeklyFallbackUnavailable("Automatic weekly CSV fallback starts Thursday Malaysia time")
        if (os.getenv("GITHUB_ACTIONS") != "true"
                or os.getenv("GITHUB_REPOSITORY") != "cod4chat1/global-ship-traffic-tracker"
                or os.getenv("GITHUB_WORKFLOW") != "Daily ship traffic update"
                or os.getenv("GITHUB_REF") != "refs/heads/main"
                or not os.getenv("GITHUB_RUN_ID", "").isdigit()):
            raise WeeklyFallbackUnavailable("Google CSV fallback requires the existing serialized main workflow")
        if self.service is None:
            from googleapiclient.discovery import build
            self.spreadsheet_id = os.environ["GOOGLE_SPREADSHEET_ID"]
            self.service = build("sheets", "v4", credentials=_credentials(), cache_discovery=False)
        before = _read_ledger(self.service, self.spreadsheet_id)
        marker = WEEKLY_RESERVATION_PREFIX + key
        for row in before[1:]:
            if not row[0]:
                continue
            if row[0] == marker:
                raise WeeklyFallbackUnavailable(f"Weekly CSV fallback already reserved/attempted for {key}")
            # Recognize explicit legacy evidence, but absence is NOT proof that
            # pre-deployment runs had no fallback. Deployment must reconcile them.
            if (week_key(_parse_run_timestamp(row[1])) == key
                    and '"acquisition": "official_cached_csv"' in str(row[8])):
                raise WeeklyFallbackUnavailable(f"Equivalent legacy CSV fallback is recorded for {key}")
        evidence = json.dumps({"schema": 1, "week": key,
                               "owner_run_id": self.owner_run_id,
                               "github_run_id": os.environ["GITHUB_RUN_ID"]}, sort_keys=True)
        claim = [marker, now.isoformat(), "", "fallback_reserved", "portwatch",
                 local.date().isoformat(), 0, 0, evidence]
        expected = [RUN_LOG_HEADERS, claim, *before[1:]]
        if len(expected) > 1000:
            raise ValueError("Weekly fallback Run_Log has no safe reservation capacity")
        if _read_ledger(self.service, self.spreadsheet_id) != before:
            raise ValueError("Run_Log changed before reservation; acquisition held")
        # No other tab, permissions, schedule, credentials or source is changed.
        self.service.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id, range="'Run_Log'!A1",
            valueInputOption="RAW", body={"majorDimension": "ROWS", "values": expected},
        ).execute()
        if _read_ledger(self.service, self.spreadsheet_id) != expected:
            raise ValueError("Run_Log reservation readback mismatch")
        self.reservation_id = marker
        self._authorized = True
        return marker
