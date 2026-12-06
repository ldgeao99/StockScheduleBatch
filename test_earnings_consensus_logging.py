import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch

import earnings_consensus_telegram as batch


class ResultLoggingTests(unittest.TestCase):
    def run_main(self, argv, run_result=None, run_error=None):
        db = Mock()
        with patch.object(batch, "init_firestore", return_value=db), \
                patch.object(batch, "update_my_schedule") as schedule, \
                patch.object(batch, "firestore", Mock(SERVER_TIMESTAMP="ts")), \
                patch.object(batch, "run", return_value=run_result, side_effect=run_error), \
                patch("sys.argv", argv), redirect_stdout(StringIO()):
            if run_error:
                with self.assertRaises(type(run_error)):
                    batch.main()
            else:
                batch.main()
        schedule.assert_called_once()
        return db.collection.return_value.add

    def test_success_is_logged(self):
        add = self.run_main(["x"], run_result={"sent": 2, "message": "상향 3 / 하향 1"})
        payload = add.call_args.args[0]
        self.assertEqual(payload["status"], "SUCCESS")
        self.assertEqual(payload["added_count"], 2)
        self.assertEqual(payload["task_name"], batch.TASK_NAME)

    def test_failure_is_logged_and_reraised(self):
        add = self.run_main(["x"], run_error=RuntimeError("WiseReport 조회 실패: curl exit 56"))
        payload = add.call_args.args[0]
        self.assertEqual(payload["status"], "FAILED")
        self.assertIn("curl exit 56", payload["message"])

    def test_non_send_day_and_dry_run_are_not_logged(self):
        add = self.run_main(["x", "--scheduled"], run_result=None)
        add.assert_not_called()

    def test_logging_error_does_not_break_batch(self):
        db = Mock()
        db.collection.return_value.add.side_effect = RuntimeError("firestore down")
        with patch.object(batch, "firestore", Mock(SERVER_TIMESTAMP="ts")), \
                patch("sys.stderr", StringIO()):
            batch.log_result(db, "SUCCESS", 1, "ok")


if __name__ == "__main__":
    unittest.main()
