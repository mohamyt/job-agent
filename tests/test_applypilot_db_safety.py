import tempfile
import unittest
from pathlib import Path

from job_applier.vendor.applypilot.tools import db


class ApplicationAttemptGateTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = db.DB_PATH
        db.DB_PATH = Path(self.temp_dir.name) / "attempts.sqlite"
        self.con = db.connect()
        self.con.execute(
            "INSERT INTO jobs (id, title, company, url, status, created_at, updated_at) "
            "VALUES ('job-1', 'Robotics Engineer', 'Example GmbH', 'https://example.com/job/1', 'queued', '2026-01-01', '2026-01-01')"
        )
        self.con.commit()

    def tearDown(self):
        self.con.close()
        db.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    def add_attempt(self, *, submitted=0, needs_manual=1, filled_fields=0, reason=""):
        self.con.execute(
            """INSERT INTO applications
               (job_id, applied_at, dry_run, submitted, filled_fields, needs_manual, manual_reason)
               VALUES ('job-1', '2026-11-16T00:00:00+00:00', 0, ?, ?, ?, ?)""",
            (submitted, filled_fields, needs_manual, reason),
        )
        self.con.commit()

    def test_zero_field_stop_is_retryable_and_not_counted_as_submitted(self):
        self.add_attempt(reason="stopped by user; outcome unconfirmed")

        self.assertNotIn("job-1", db.skip_ids(self.con))
        self.assertFalse(db.role_submitted(self.con, "Example GmbH", "Robotics Engineer"))

    def test_submit_without_acknowledgement_stays_blocked(self):
        self.add_attempt(filled_fields=12, reason="submit didn't confirm")

        self.assertIn("job-1", db.skip_ids(self.con))
        self.assertFalse(db.role_submitted(self.con, "Example GmbH", "Robotics Engineer"))

    def test_confirmed_submission_is_counted_and_blocked(self):
        self.add_attempt(submitted=1, needs_manual=0, filled_fields=12, reason="")

        self.assertIn("job-1", db.skip_ids(self.con))
        self.assertTrue(db.role_submitted(self.con, "Example GmbH", "Robotics Engineer"))

    def test_missing_submit_button_is_a_safe_retry(self):
        self.add_attempt(filled_fields=12, reason="no Submit button found — form may need another look")

        self.assertNotIn("job-1", db.skip_ids(self.con))

    def test_reviewed_pre_submit_evidence_is_retryable(self):
        self.add_attempt(
            filled_fields=153,
            reason="pre-submit evidence: XING step 1 of 4; phone validation blocked Continue; no submit action was available",
        )

        self.assertNotIn("job-1", db.skip_ids(self.con))


if __name__ == "__main__":
    unittest.main()
