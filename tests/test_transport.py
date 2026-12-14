import sqlite3
import unittest

from primus_gateway.transport import (
    PollSchedule, retry_after, retryable_status, serve_loop,
)


class ScheduleTest(unittest.TestCase):
    def test_fixed_and_adaptive(self):
        fixed = PollSchedule()
        self.assertEqual(fixed.success(0, completed=0, pending=0, read_calls=1), 3)
        self.assertEqual(PollSchedule(interval=2).success(
            0, completed=0, pending=0, read_calls=1), 2)
        adaptive = PollSchedule(adaptive=True, now=0)
        self.assertEqual(adaptive.success(100, completed=1, pending=1, read_calls=1), 2)
        self.assertEqual(adaptive.success(300, completed=0, pending=0, read_calls=1), 3)
        self.assertEqual(adaptive.success(300, completed=0, pending=0, read_calls=2), 4)
        self.assertEqual(adaptive.success(700, completed=0, pending=0, read_calls=1), 6)
        self.assertEqual(adaptive.success(700, completed=1, pending=0, read_calls=1), 2)

    def test_failures_and_retry_after(self):
        schedule = PollSchedule()
        self.assertEqual(schedule.failed(429), 15)
        self.assertEqual(schedule.failed(429), 30)
        self.assertEqual(schedule.failed(429), 60)
        self.assertEqual(schedule.failed(429, 90), 90)
        self.assertEqual(schedule.locked(), 90)
        self.assertEqual(schedule.success(0, completed=0, pending=0, read_calls=1), 3)
        self.assertEqual(schedule.failed(503), 6)
        self.assertEqual(schedule.failed(503, "invalid"), 12)
        self.assertEqual(retry_after({"Retry-After": "120"}), 120)
        self.assertIsNone(retry_after({"Retry-After": "soon"}))
        self.assertTrue(retryable_status(None))
        self.assertTrue(retryable_status(409))
        self.assertTrue(retryable_status(429))
        self.assertTrue(retryable_status(503))
        self.assertFalse(retryable_status(403))


class LoopTest(unittest.TestCase):
    def test_stop_reload_and_once(self):
        calls = []
        self.assertEqual(serve_loop(lambda: calls.append(1) or 0,
                                    stop=lambda: True), "stop")
        self.assertEqual(calls, [])
        self.assertEqual(serve_loop(lambda: calls.append(1) or 0,
                                    reload=lambda: True), "reload")
        self.assertEqual(calls, [])
        self.assertEqual(serve_loop(lambda: calls.append(1) or 0, once=True), "once")
        self.assertEqual(calls, [1])

    def test_locked_journal_retries_then_stops(self):
        calls = []
        logs = []

        def poll():
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return 1

        result = serve_loop(
            poll, stop=lambda: len(calls) >= 2, log=logs.append,
            sleep=lambda _: None,
        )
        self.assertEqual(result, "stop")
        self.assertEqual(len(calls), 2)
        self.assertTrue(any("JOURNAL" in line for line in logs))

    def test_idle_maintenance_is_isolated(self):
        calls = []
        messages = []

        def poll():
            calls.append(1)
            if len(calls) == 1:
                return 1
            return 0

        def maintenance():
            messages.append("maintenance")
            raise RuntimeError("cloud unavailable")

        result = serve_loop(
            poll, stop=lambda: len(calls) >= 2, log=messages.append,
            on_idle=maintenance, sleep=lambda _: None,
        )
        self.assertEqual(result, "stop")
        self.assertIn("maintenance", messages)
        self.assertTrue(any("MAINTENANCE" in line for line in messages))
        self.assertFalse(any("ERROR" in line for line in messages))

    def test_heartbeat_and_stats(self):
        lines = []
        calls = []

        def poll():
            calls.append(1)
            return 0

        serve_loop(
            poll, stop=lambda: len(calls) >= 1, log=lines.append,
            stats={"pending": 2, "read_calls": 1, "read_mode": "metadata"},
            sleep=lambda _: None,
        )
        self.assertTrue(any("ONLINE" in line and "pending=2" in line
                            and "read=metadata" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
