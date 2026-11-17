import copy
import io
import json
import os
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from ship_traffic.cli import _parser, run
from ship_traffic.config import load_config
from ship_traffic.google_delivery import RUN_LOG_HEADERS, merge_run_log_rows
from ship_traffic.providers import FixtureProvider
from ship_traffic.weekly_fallback import (
    WeeklyFallbackGate, WeeklyFallbackStateError, WeeklyFallbackUnavailable, week_key,
)

ROOT = Path(__file__).resolve().parents[1]
THURSDAY = datetime(2026, 11, 12, 0, tzinfo=timezone.utc)
ENV = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "cod4chat1/global-ship-traffic-tracker",
       "GITHUB_WORKFLOW": "Daily ship traffic update", "GITHUB_REF": "refs/heads/main",
       "GITHUB_RUN_ID": "12345"}


class FakeLedger:
    def __init__(self, rows=None):
        self.matrix = copy.deepcopy(rows or [RUN_LOG_HEADERS])
        self.service = MagicMock()
        self.api = self.service.spreadsheets.return_value
        self.grid = {"rowCount": 1000, "columnCount": 26}
        self.api.get.return_value.execute.side_effect = lambda: {
            "sheets": [{"properties": {"title": "Run_Log", "gridProperties": self.grid}}]}
        self.api.values.return_value.get.return_value.execute.side_effect = lambda: {
            "values": copy.deepcopy(self.matrix)}
        def update(**kwargs):
            request = MagicMock()
            def execute():
                # Match Sheets values.update: empty arrays/nulls skip cells,
                # unlike assigning a replacement matrix in a simplistic fake.
                for index, row in enumerate(kwargs["body"]["values"]):
                    while len(self.matrix) <= index:
                        self.matrix.append([])
                    for column, value in enumerate(row):
                        if value is None:
                            continue
                        while len(self.matrix[index]) <= column:
                            self.matrix[index].append("")
                        self.matrix[index][column] = value
                return {}
            request.execute.side_effect = execute
            return request
        self.api.values.return_value.update.side_effect = update

    def gate(self, now=THURSDAY, automatic=True):
        return WeeklyFallbackGate("local-run-uuid", automatic=automatic, clock=lambda: now,
                                  service=self.service, spreadsheet_id="test-only")


class WeeklyGateTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_week_uses_malaysia_wall_clock_and_iso_year(self):
        self.assertEqual(week_key(datetime(2026, 11, 8, 15, 59, tzinfo=timezone.utc)), "2026-W45")
        self.assertEqual(week_key(datetime(2026, 11, 8, 16, tzinfo=timezone.utc)), "2026-W46")
        self.assertEqual(week_key(datetime(2027, 1, 1, tzinfo=timezone.utc)), "2026-W53")
        with self.assertRaises(ValueError): week_key(datetime(2026, 11, 12))

    def test_automatic_first_failure_is_eligible_every_day(self):
        for day in range(9, 16):
            with self.subTest(day=day):
                ledger = FakeLedger()
                now = datetime(2026, 11, day, 0, tzinfo=timezone.utc)
                self.assertEqual(ledger.gate(now).authorize(), "weekly-imf-backup:2026-W46")
                with self.assertRaises(WeeklyFallbackUnavailable):
                    ledger.gate(now, False).authorize()
                with self.assertRaises(WeeklyFallbackUnavailable):
                    ledger.gate(datetime(2026, 11, 15, 15, tzinfo=timezone.utc)).authorize()
                self.assertEqual(ledger.api.values.return_value.update.call_count, 1)

    def test_claim_readback_once_shared_by_both_feeds_and_fresh_runner(self):
        ledger = FakeLedger()
        gate = ledger.gate()
        self.assertEqual(gate.authorize(), gate.authorize())
        self.assertEqual(ledger.api.values.return_value.update.call_count, 1)
        self.assertEqual(ledger.api.values.return_value.get.call_count, 3)
        with self.assertRaises(WeeklyFallbackUnavailable): ledger.gate().authorize()
        self.assertEqual(ledger.api.values.return_value.update.call_count, 1)
        evidence = json.loads(ledger.matrix[1][8])
        self.assertEqual(evidence["owner_run_id"], "local-run-uuid")

    def test_interrupted_attempt_consumes_week_next_week_is_available(self):
        ledger = FakeLedger()
        ledger.gate().authorize()
        with self.assertRaises(WeeklyFallbackUnavailable): ledger.gate().authorize()
        next_week = datetime(2026, 11, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(ledger.gate(next_week).authorize(), "weekly-imf-backup:2026-W47")

    def test_future_requested_observation_date_cannot_choose_reservation_week(self):
        # Gate does not take --date at all; only its timezone-aware wall clock.
        ledger = FakeLedger()
        ledger.gate().authorize()
        self.assertEqual(ledger.matrix[1][5], "2026-11-12")

    def test_outside_workflow_or_branch_cannot_claim(self):
        for key, value in [("GITHUB_ACTIONS", "false"), ("GITHUB_REF", "refs/heads/test"),
                           ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_RUN_ID", ""),
                           ("GITHUB_WORKFLOW", "Other writer")]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                ledger = FakeLedger()
                with self.assertRaises(WeeklyFallbackUnavailable): ledger.gate().authorize()
                ledger.api.get.assert_not_called()

    def test_read_and_write_uncertainty_are_cached_not_retried(self):
        for write_failure in (False, True):
            ledger = FakeLedger()
            if write_failure:
                def uncertain(**kwargs):
                    request = MagicMock()
                    def execute():
                        ledger.matrix = copy.deepcopy(kwargs["body"]["values"])
                        raise RuntimeError("response lost after write")
                    request.execute.side_effect = execute
                    return request
                ledger.api.values.return_value.update.side_effect = uncertain
            else:
                ledger.api.get.return_value.execute.side_effect = RuntimeError("read timeout")
            gate = ledger.gate()
            for _ in range(2):
                with self.assertRaisesRegex(WeeklyFallbackStateError, "do not retry"): gate.authorize()
            self.assertEqual(ledger.api.values.return_value.update.call_count, int(write_failure))
            if write_failure:
                with self.assertRaises(WeeklyFallbackUnavailable): ledger.gate().authorize()

    def test_changed_state_or_failed_readback_stops_acquisition(self):
        for change_before in (False, True):
            ledger = FakeLedger()
            calls = 0
            def read():
                nonlocal calls
                calls += 1
                if calls == (2 if change_before else 3):
                    return {"values": [RUN_LOG_HEADERS, ["other", THURSDAY.isoformat()]]}
                return {"values": copy.deepcopy(ledger.matrix)}
            ledger.api.values.return_value.get.return_value.execute.side_effect = read
            with self.assertRaises(WeeklyFallbackStateError): ledger.gate().authorize()
            self.assertEqual(ledger.api.values.return_value.update.call_count, 0 if change_before else 1)

    def test_bounds_header_duplicate_malformed_ledger_and_full_log_fail_closed(self):
        cases = []
        bad = FakeLedger(); bad.grid["rowCount"] = 1001; cases.append(bad)
        bad = FakeLedger(); bad.matrix[0] = ["Changed"]; cases.append(bad)
        cases.append(FakeLedger([RUN_LOG_HEADERS, ["a", "bad-date"]]))
        cases.append(FakeLedger([RUN_LOG_HEADERS, ["a", THURSDAY.isoformat()], ["a", THURSDAY.isoformat()]]))
        cases.append(FakeLedger([RUN_LOG_HEADERS, ["weekly-imf-backup:2026-W46", THURSDAY.isoformat()]]))
        cases.append(FakeLedger([RUN_LOG_HEADERS, *[[str(i), THURSDAY.isoformat()] for i in range(999)]]))
        for ledger in cases:
            with self.subTest(matrix_length=len(ledger.matrix)), self.assertRaises(WeeklyFallbackStateError):
                ledger.gate().authorize()
            ledger.api.values.return_value.update.assert_not_called()

    def test_blank_rows_and_normal_completion_preserve_distinct_claim(self):
        ledger = FakeLedger([RUN_LOG_HEADERS, [], ["old", THURSDAY.isoformat()], []])
        marker = ledger.gate().authorize()
        self.assertEqual(sum(bool(row) and row[0] == "old" for row in ledger.matrix), 1)
        self.assertEqual(ledger.matrix[2], [""] * 9)
        merged = merge_run_log_rows(ledger.matrix[1:], {
            "run_id": "local-run-uuid", "started_at": THURSDAY.isoformat(), "status": "failed"}, now=THURSDAY)
        self.assertEqual(sum(row[0] == marker for row in merged[1:]), 1)
        with self.assertRaises(ValueError):
            merge_run_log_rows([[marker, "bad-date"]], {
                "run_id": "ordinary", "started_at": THURSDAY.isoformat()}, now=THURSDAY)

    def test_explicit_legacy_evidence_blocks_equivalent_week(self):
        ledger = FakeLedger([RUN_LOG_HEADERS, ["legacy", THURSDAY.isoformat(), "", "no_new_data",
                            "portwatch", "2026-11-12", 1, 0,
                            'acquisition health: {"strait": {"acquisition": "official_cached_csv"}}']])
        with self.assertRaisesRegex(WeeklyFallbackUnavailable, "legacy"): ledger.gate().authorize()
        ledger.api.values.return_value.update.assert_not_called()


class WeeklyCliTests(unittest.TestCase):
    def test_flag_parsing(self):
        args = _parser().parse_args(["run", "--weekly-csv-fallback", "--google"])
        self.assertTrue(args.weekly_csv_fallback)
        self.assertFalse(args.csv_fallback)

    def scenario(self, *, primary_fails=False, reservation_error=None, stale=False,
                 google=True, explicit=False):
        target = date(2026, 11, 12)
        config = load_config(ROOT / "config/areas.json")
        with tempfile.TemporaryDirectory() as td:
            args = Namespace(provider="portwatch", date=target.isoformat(), history_days=1,
                             config=str(ROOT / "config/areas.json"), database=str(Path(td) / "fresh.db"),
                             output_dir=str(Path(td) / "artifacts"), google=google,
                             csv_fallback=explicit, weekly_csv_fallback=not explicit)
            gate = MagicMock()
            gate.authorize.side_effect = reservation_error
            gate.authorize.return_value = "weekly-imf-backup:2026-W46"
            fallback = MagicMock()
            fallback.provenance = {"port": {}, "strait": {}}
            def observations(areas, start, end):
                return [replace(x, source="IMF PortWatch", availability="available")
                        for x in FixtureProvider().fetch(areas, start, end)]
            fallback.fetch.side_effect = observations
            def primary(areas, start, end):
                if primary_fails is True or primary_fails == areas[0].type:
                    raise RuntimeError("API failure")
                return observations(areas, start, end)
            with (patch("ship_traffic.cli.PortWatchProvider.fetch", side_effect=primary),
                  patch("ship_traffic.cli.WeeklyFallbackGate", return_value=gate) as constructor,
                  patch("ship_traffic.portwatch_csv.PortWatchCsvFallback", return_value=fallback) as csv_constructor,
                  patch("ship_traffic.cli.current_dashboard_date", return_value=target if stale else date(2026, 11, 11)),
                  patch("ship_traffic.cli.deliver", return_value={}) as publish,
                  patch("ship_traffic.cli.write_outputs", return_value={"screenshot": "test.png"}) as outputs,
                  patch("ship_traffic.cli.sync_run_log") as log,
                  redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
                result = run(args)
            return result, gate, fallback, constructor, csv_constructor, publish, outputs, log

    def test_healthy_primary_does_not_reserve_or_download_csv(self):
        result, gate, fallback, _, constructor, publish, _, _ = self.scenario()
        self.assertEqual(result, 0)
        gate.authorize.assert_not_called(); fallback.fetch.assert_not_called(); constructor.assert_not_called()
        publish.assert_called_once()

    def test_failed_primary_uses_one_gate_for_both_feeds(self):
        result, gate, fallback, constructor, csv_constructor, publish, _, _ = self.scenario(primary_fails=True)
        self.assertEqual(result, 0)
        constructor.assert_called_once(); csv_constructor.assert_called_once()
        self.assertTrue(constructor.call_args.kwargs["automatic"])
        self.assertEqual(gate.authorize.call_count, 2)
        self.assertEqual(fallback.fetch.call_count, 2)
        publish.assert_called_once()

    def test_consumed_week_and_uncertain_reservation_never_fetch_or_publish(self):
        for error in [WeeklyFallbackUnavailable("already reserved"), WeeklyFallbackStateError("uncertain")]:
            result, _, fallback, _, constructor, publish, output, log = self.scenario(primary_fails=True, reservation_error=error)
            self.assertEqual(result, 1)
            fallback.fetch.assert_not_called(); constructor.assert_not_called()
            publish.assert_not_called(); output.assert_not_called()
            self.assertEqual(log.call_count, 0 if isinstance(error, WeeklyFallbackStateError) else 1)

    def test_manual_google_mode_uses_same_gate_and_stale_data_never_publishes(self):
        result, _, _, constructor, _, publish, output, _ = self.scenario(primary_fails=True, stale=True, explicit=True)
        self.assertEqual(result, 0)
        self.assertFalse(constructor.call_args.kwargs["automatic"])
        publish.assert_not_called(); output.assert_not_called()

    def test_uncertain_claim_with_one_healthy_feed_holds_every_report_write(self):
        for failed in ("port", "strait"):
            result, _, fallback, _, _, publish, output, log = self.scenario(
                primary_fails=failed, reservation_error=WeeklyFallbackStateError("uncertain"))
            self.assertEqual(result, 1)
            fallback.fetch.assert_not_called(); publish.assert_not_called()
            output.assert_not_called(); log.assert_not_called()

    def test_automatic_mode_requires_google(self):
        result, gate, fallback, _, _, publish, _, _ = self.scenario(google=False)
        self.assertEqual(result, 1)
        gate.authorize.assert_not_called(); fallback.fetch.assert_not_called(); publish.assert_not_called()

    def test_workflow_keeps_schedule_lock_permissions_panels_and_manual_option(self):
        workflow = (ROOT / ".github/workflows/daily-ship-traffic.yml").read_text()
        for expected in ['cron: "0 0 * * *"', 'group: daily-ship-traffic-update',
                         'cancel-in-progress: false', 'contents: read', 'issues: write',
                         "github.event_name == 'schedule' && '--weekly-csv-fallback'",
                         "inputs.csv_fallback && '--csv-fallback'",
                         'python -m ship_traffic.singapore_monthly',
                         'python -m ship_traffic.los_angeles_monthly',
                         'python -m ship_traffic.europe_quarterly']:
            self.assertIn(expected, workflow)
        self.assertEqual(workflow.count('cron:'), 1)
        self.assertNotIn('actions: write', workflow)


if __name__ == "__main__": unittest.main()

