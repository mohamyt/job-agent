import unittest
from unittest import mock

from integrations import gsheets


class FakeWorksheet:
    def __init__(self, values):
        self.values = values
        self.id = 123
        self.spreadsheet_id = "fake-sheet"
        self.client = FakeGoogleClient()

    def get_all_values(self):
        return self.values

    def update_cell(self, row, column, value):
        while len(self.values[row - 1]) < column:
            self.values[row - 1].append("")
        self.values[row - 1][column - 1] = value


class FakeGoogleClient:
    def __init__(self):
        self.batches = []

    def batch_update(self, spreadsheet_id, body):
        self.batches.append((spreadsheet_id, body))


class FakeGoogleResponse:
    status_code = 502
    text = "temporary upstream failure"

    def json(self):
        raise ValueError("Google returned an HTML error page")


class GoogleSheetRowTests(unittest.TestCase):
    def test_ignores_checkbox_validation_tail_rows_without_job_urls(self):
        headers = list(gsheets.HEADERS)
        job = ["FALSE", "FALSE", "FALSE", "FALSE", "2026-11-10 09:00", "LinkedIn",
               "Engineer", "Example Co", "Example City", "https://linkedin.com/jobs/view/1",
               "80", "TRUE", "", "", "", "", "", "Pending", "", ""]
        blank_checkbox_row = ["FALSE", "FALSE", "FALSE", "FALSE"] + [""] * (len(headers) - 4)
        sheet = FakeWorksheet([headers, job] + [blank_checkbox_row] * 1029)
        with mock.patch.object(gsheets, "_get_worksheet", return_value=sheet):
            rows = gsheets.get_all_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["url"], "https://linkedin.com/jobs/view/1")

    def test_checkbox_columns_remain_in_new_row_format_but_are_not_workflow_state(self):
        self.assertEqual(gsheets.HEADERS[:4], [
            "manual_apply", "automatic_apply", "reject_failure", "pending action",
        ])
        self.assertIn("reject_failure", gsheets._CHECKBOX_HEADERS)
        self.assertIn("pending_action", gsheets._CHECKBOX_HEADERS)

    def test_status_and_checkbox_updates_reuse_cached_url_index(self):
        headers = list(gsheets.HEADERS)
        job = ["FALSE", "FALSE", "FALSE", "FALSE", "2026-11-10 09:00", "LinkedIn",
               "Engineer", "Example Co", "Example City", "https://linkedin.com/jobs/view/1",
               "80", "TRUE", "", "", "", "", "", "Applying", "", ""]
        sheet = FakeWorksheet([headers, job])
        with mock.patch.object(gsheets, "_get_worksheet", return_value=sheet), \
             mock.patch.object(gsheets, "_sheet_headers_cache", None), \
             mock.patch.object(gsheets, "_url_rows_cache", None):
            gsheets._cache_sheet_index(sheet.values)
            with mock.patch.object(gsheets, "_refresh_sheet_index", side_effect=AssertionError("unexpected read")):
                gsheets.update_status("https://linkedin.com/jobs/view/1", "Applied")
                gsheets.update_application_flags(
                    "https://linkedin.com/jobs/view/1", automatic_apply=True,
                )
        self.assertEqual(sheet.values[1][17], "Applied")
        self.assertIs(sheet.values[1][1], True)

    def test_checkbox_write_retries_transient_api_error_without_masking_it(self):
        headers = list(gsheets.HEADERS)
        job = ["FALSE", "FALSE", "FALSE", "FALSE", "2026-11-10 09:00", "LinkedIn",
               "Engineer", "Example Co", "Example City", "https://linkedin.com/jobs/view/1",
               "80", "TRUE", "", "", "", "", "", "Pending", "", ""]
        sheet = FakeWorksheet([headers, job])
        original_update = sheet.update_cell
        calls = 0

        def flaky_update(row, column, value):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise gsheets.gspread.exceptions.APIError(FakeGoogleResponse())
            return original_update(row, column, value)

        sheet.update_cell = flaky_update
        with mock.patch.object(gsheets, "_get_worksheet", return_value=sheet), \
             mock.patch.object(gsheets, "_sheet_headers_cache", None), \
             mock.patch.object(gsheets, "_url_rows_cache", None), \
             mock.patch.object(gsheets.time, "sleep"):
            gsheets._cache_sheet_index(sheet.values)
            gsheets.update_application_flags(
                "https://linkedin.com/jobs/view/1", automatic_apply=True,
            )

        self.assertEqual(calls, 2)
        self.assertIs(sheet.values[1][1], True)

    def test_missing_url_is_a_noop_for_checkbox_updates(self):
        sheet = FakeWorksheet([list(gsheets.HEADERS)])
        with mock.patch.object(gsheets, "_get_worksheet", return_value=sheet), \
             mock.patch.object(gsheets, "_sheet_headers_cache", None), \
             mock.patch.object(gsheets, "_url_rows_cache", None):
            gsheets.update_application_flags("https://missing.example/job", automatic_apply=True)

    def test_sort_matches_sorts_complete_populated_rows_by_saved_date_descending(self):
        headers = list(gsheets.HEADERS)
        earlier = [False, False, False, False, "2026-11-10 09:00", "Board", "Earlier"] + [""] * 13
        later = [False, False, False, False, "2026-11-12 10:30", "Board", "Later"] + [""] * 13
        blank_checkbox_row = [False, False, False, False] + [""] * (len(headers) - 4)
        sheet = FakeWorksheet([headers, earlier, later, blank_checkbox_row])

        with mock.patch.object(gsheets, "_get_worksheet", return_value=sheet), \
             mock.patch.object(gsheets, "_sheet_headers_cache", None), \
             mock.patch.object(gsheets, "_url_rows_cache", None):
            count = gsheets.sort_matches_latest_first()

        self.assertEqual(count, 2)
        self.assertEqual(len(sheet.client.batches), 1)
        requests = sheet.client.batches[0][1]["requests"]
        request = requests[-1]["sortRange"]
        self.assertEqual(request["range"]["startRowIndex"], 1)
        self.assertEqual(request["range"]["endRowIndex"], 3)
        self.assertEqual(request["range"]["startColumnIndex"], 0)
        self.assertEqual(request["sortSpecs"], [{"dimensionIndex": 4, "sortOrder": "DESCENDING"}])
        self.assertTrue(all("updateCells" in item for item in requests[:2]))
        self.assertIn("repeatCell", requests[-2])
        date_updates = [
            item["updateCells"] for item in requests
            if "updateCells" in item
            and item["updateCells"]["range"].get("startColumnIndex") == 4
        ]
        self.assertEqual(len(date_updates), 2)
        self.assertEqual(
            date_updates[0]["rows"][0]["values"][0]["userEnteredValue"]["numberValue"],
            gsheets._date_saved_serial("2026-11-10 09:00"),
        )


if __name__ == "__main__":
    unittest.main()
