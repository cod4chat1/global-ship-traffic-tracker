import calendar
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

from ship_traffic.los_angeles_monthly import HEADERS, discover_years, latest_published, parse_monthly, refresh


def fixture(september="1,042,652.30", october=""):
    header = "<tr>" + "".join(f"<td>{value}</td>" for value in HEADERS) + "</tr>"
    rows = []
    for month in calendar.month_name[1:]:
        fields = [month] + [""] * 8
        if month == "September":
            fields = [month, "545,695.60", "1,487.70", "547,183.30", "125,750.75", "369,718.25", "495,469.00", september, "18.07"]
        if month == "October" and october: fields[7] = october
        rows.append("<tr>" + "".join(f"<td>{x}</td>" for x in fields) + "</tr>")
    rows.append("<tr><td>Total Calendar Year 2026</td><td>8,081,625.55</td></tr>")
    return "<h2>2026 Port of Los Angeles Container Statistics (Year-To-Date)</h2><table>" + header + "".join(rows) + "</table>"


class LosAngelesTests(unittest.TestCase):
    def test_downloaded_official_2026_page(self):
        html = (Path(__file__).parent / "la_official_2026.html").read_text(encoding="utf-8")
        self.assertEqual(parse_monthly(html), ("2026-09", Decimal("1042652.30")))

    def test_official_sample_and_blank_following_months(self):
        self.assertEqual(parse_monthly(fixture()), ("2026-09", Decimal("1042652.30")))

    def test_partial_and_unreconciled_rows_fail(self):
        with self.assertRaises(ValueError): parse_monthly(fixture(october="1"))
        with self.assertRaises(ValueError): parse_monthly(fixture(september="999"))

    def test_wrong_year_or_headers_fail(self):
        with self.assertRaises(ValueError): parse_monthly(fixture().replace("2026 Port", "2025 Port"))
        with self.assertRaises(ValueError): parse_monthly(fixture().replace("Total TEUs", "Other TEUs"))

    def test_rollover_discovers_only_official_year_links(self):
        html = '<a href="/Business/statistics/Container-Statistics/Historical-TEU-Statistics-2026">2026</a><a href="https://evil.example/business/statistics/container-statistics/historical-teu-statistics-2027">2027</a>'
        self.assertEqual(discover_years(html, 2027)[0][0], 2026)
        html += '<a href="/business/statistics/container-statistics/historical-teu-statistics-2027">2027</a>'
        self.assertEqual(discover_years(html, 2027)[0][0], 2027)
        self.assertEqual(parse_monthly(fixture().replace("2026 Port", "2027 Port"), 2027)[0], "2027-09")
        blank = fixture().replace("2026 Port", "2027 Port").replace("545,695.60", "").replace("1,487.70", "").replace("547,183.30", "").replace("125,750.75", "").replace("369,718.25", "").replace("495,469.00", "").replace("1,042,652.30", "").replace("18.07", "")
        month, _, _ = latest_published(html, 2027, lambda url: blank if url.endswith("2027") else fixture())
        self.assertEqual(month, "2026-09")

    def test_old_data_or_changed_identity_does_not_write(self):
        service = MagicMock()
        values = service.spreadsheets.return_value.values.return_value
        rows = [["title"], ["Measure", "Container throughput, all imports and exports (loaded and empty)"], ["Latest month", "September 2026"], ["Total", "1,042,652.30 TEU"], ["Source", "Port of Los Angeles"], ["Source checked", "time"], ["Coverage", "LA only"], ["Refresh", "manual"], ["Source data", "url"], ["Next month", "unknown"], ["Reuse", "credit"]]
        values.get.return_value.execute.return_value = {"values": rows}
        with self.assertRaisesRegex(ValueError, "older"):
            refresh(service, "sheet", "2026-08", Decimal("955906.50"), "url", datetime.now(timezone.utc))
        rows[1][1] = "vessel count"
        with self.assertRaisesRegex(ValueError, "identity"):
            refresh(service, "sheet", "2026-09", Decimal("1042652.30"), "url", datetime.now(timezone.utc))
        values.batchUpdate.assert_not_called()

    def test_uncertain_write_not_retried(self):
        service = MagicMock()
        values = service.spreadsheets.return_value.values.return_value
        values.get.return_value.execute.return_value = {"values": [["title"], ["Measure", "Container throughput, all imports and exports (loaded and empty)"], ["Latest month", "September 2026"], ["Total", "1,042,652.30 TEU"], ["Source", "Port of Los Angeles"], ["Source checked", "time"], ["Coverage", "LA only"], ["Refresh", "manual"], ["Source data", "url"], ["Next month", "unknown"], ["Reuse", "credit"]]}
        values.batchUpdate.return_value.execute.side_effect = OSError("uncertain")
        with self.assertRaises(OSError):
            refresh(service, "sheet", "2026-09", Decimal("1042652.30"), "url", datetime.now(timezone.utc))
        values.batchUpdate.assert_called_once()

    def test_unchanged_refresh_checks_metadata_and_readback(self):
        service = MagicMock()
        values = service.spreadsheets.return_value.values.return_value
        panel = [["title"], ["Measure", "Container throughput, all imports and exports (loaded and empty)"], ["Latest month", "September 2026"], ["Total", "1,042,652.30 TEU"], ["Source", "Port of Los Angeles"], ["Source checked", "time"], ["Coverage", "LA only"], ["Refresh", "manual"], ["Source data", "url"], ["Next month", "unknown"], ["Reuse", "credit"]]
        readback = [["September 2026"], ["1,042,652.30 TEU"], ["Port of Los Angeles"], ["1 November 2026, 10:30 UTC"], ["LA only"], ["Automatically checked by the existing workflow."], ["url"], ["Latest published month shown above; blank months unavailable."]]
        values.get.return_value.execute.side_effect = [{"values": panel}, {"values": readback}]
        result = refresh(service, "sheet", "2026-09", Decimal("1042652.30"), "url", datetime(2026,11,1,10,30,tzinfo=timezone.utc))
        self.assertEqual(result, "unchanged")
        ranges = [item["range"] for item in values.batchUpdate.call_args.kwargs["body"]["data"]]
        self.assertEqual(ranges, ["'Los Angeles Monthly'!B6", "'Los Angeles Monthly'!B8:B10"])

from urllib.error import HTTPError, URLError
from ship_traffic.los_angeles_monthly import fetch_latest, INDEX, SourceDeferred, main
class SourceFallbackTests(unittest.TestCase):
    current = INDEX+"/historical-teu-statistics-2026"
    following = INDEX+"/historical-teu-statistics-2027"
    alternate = INDEX+"/Historical-TEU-Statistics-2026"
    def test_exact_year_skips_failed_index(self):
        valid=fixture().replace("September", "September")
        def fetch(url):
            self.assertEqual(url,self.current)
            return valid
        self.assertEqual(fetch_latest(2026,fetch),("2026-09",Decimal("1042652.30"),self.current))
    def test_index_fallback_keeps_valid_same_year(self):
        def fetch(url):
            if url==self.current: raise URLError("test")
            if url==INDEX: return f'<a href="{self.alternate}">2026</a>'
            self.assertEqual(url,self.alternate)
            return fixture()
        self.assertEqual(fetch_latest(2026,fetch)[2],self.alternate)
    def test_explicit_not_found_rollover_without_index(self):
        def fetch(url):
            if url==self.following: raise HTTPError(url,404,"test",None,None)
            if url==INDEX: raise URLError("test")
            self.assertEqual(url,self.current)
            return fixture()
        self.assertEqual(fetch_latest(2027,fetch),("2026-09",Decimal("1042652.30"),self.current))
    def test_transient_failure_does_not_guess_previous_year(self):
        seen=[]
        def fetch(url):
            seen.append(url)
            raise URLError("unavailable")
        with self.assertRaisesRegex(SourceDeferred, 'annual URLError; index URLError'): fetch_latest(2027,fetch)
        self.assertEqual(seen,[self.following,INDEX])
    def test_bad_data_remains_a_failure(self):
        def fetch(url):
            if url==INDEX: raise URLError("test")
            return fixture(september="999")
        with self.assertRaisesRegex(ValueError, 'do not reconcile'): fetch_latest(2026,fetch)

    def test_index_old_year_after_transient_current_failure_is_not_fresh(self):
        def fetch(url):
            if url==self.following: raise URLError("test")
            if url==INDEX: return f'<a href="{self.current}">2026</a>'
            return fixture()
        with self.assertRaisesRegex(SourceDeferred, "index only older data"): fetch_latest(2027,fetch)

    def test_403_source_only_deferral_marks_summary_and_never_authenticates(self):
        from unittest.mock import patch, mock_open
        with patch("ship_traffic.los_angeles_monthly.read_page", side_effect=lambda url: (_ for _ in ()).throw(HTTPError(url,403,"test",None,None))), patch("ship_traffic.los_angeles_monthly._credentials") as auth, patch.dict("os.environ", {"GITHUB_STEP_SUMMARY":"fake-summary"}), patch("builtins.open",mock_open()) as summarize:
            self.assertEqual(main(),0)
            auth.assert_not_called()
            self.assertIn("LA_SOURCE_DEFERRED: annual HTTP 403; index HTTP 403",summarize().write.call_args.args[0])
            self.assertIn("Kept last verified values and timestamp",summarize().write.call_args.args[0])

    def test_parse_and_google_publication_errors_fail(self):
        from unittest.mock import patch
        import sys, types
        google=types.ModuleType("googleapiclient")
        discovery=types.ModuleType("googleapiclient.discovery")
        discovery.build=MagicMock()
        with patch.dict(sys.modules, {"googleapiclient":google,"googleapiclient.discovery":discovery}), patch("ship_traffic.los_angeles_monthly._credentials"), patch.dict("os.environ", {"GOOGLE_SPREADSHEET_ID":"fake-id"}):
            with patch("ship_traffic.los_angeles_monthly.fetch_latest",side_effect=ValueError("bad rows")):
                self.assertEqual(main(),1)
                discovery.build.assert_not_called()
            with patch("ship_traffic.los_angeles_monthly.fetch_latest",return_value=("2025-09",Decimal("1042652.30"),"url")), patch("ship_traffic.los_angeles_monthly.refresh",side_effect=HTTPError("url",403,"google-denied",None,None)) as publish:
                self.assertEqual(main(),1)
                publish.assert_called_once()
