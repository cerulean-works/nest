"""The Controller's bounded monitoring signals (#114), without a database."""

import importlib.util
import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

from nest import _logging, signals
from nest.admission import REMOTE_APPLICATION_ERROR, build_failure_side
from nest.auth.google import SIGN_IN_ERRORS
from nest.auth.web import _Handler
from nest.backends.slurm import BUILD_NODE_FAILED_REASON, OPERATOR_SIDE_BUILD_REASON
from nest.db.connection import DatabaseError

ROOT = Path(__file__).resolve().parents[1]


def _monitor():
    loaded = sys.modules.get("nest_monitor")
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location("nest_monitor", ROOT / "scripts/nest-monitor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


monitor = _monitor()


class VocabularyTests(unittest.TestCase):
    def test_the_monitor_copy_matches(self):
        self.assertEqual(monitor.SIGNALS, signals.SIGNALS)
        self.assertEqual(set(monitor.SIGNAL_METRICS), set(signals.SIGNALS))

    def test_sign_in_reasons_are_the_refusals_and_none(self):
        self.assertEqual(set(signals.SIGN_IN_REASONS), {"none", *SIGN_IN_ERRORS})

    def test_values_are_valid_label_values(self):
        for name, spec in signals.SIGNALS.items():
            for field, allowed in spec.items():
                for value in (*allowed, signals.OTHER):
                    self.assertRegex(value, r"^[a-z_]{1,32}$", (name, field))

    def test_unknown_values_become_other_and_unknown_fields_are_refused(self):
        self.assertEqual(
            signals.line("sign_in", outcome="failed", reason="token=abc 203.0.113.9"),
            "signal sign_in outcome=failed reason=other",
        )
        self.assertEqual(
            signals.line("env_build", side="operator", outcome="failed"),
            "signal env_build outcome=failed side=operator",
        )
        with self.assertRaises(ValueError):
            signals.line("sign_in", outcome="ok")
        with self.assertRaises(ValueError):
            signals.line("sign_in", outcome="ok", reason="none", user="x")
        with self.assertRaises(ValueError):
            signals.line("nope", outcome="ok")

    def test_emit_never_raises_and_writes_no_signal_for_a_mistake(self):
        with self.assertLogs("nest", "INFO") as logs:
            signals.emit("sign_in", outcome="ok")
            signals.emit("nope", outcome="ok")
        self.assertEqual(
            logs.output,
            [
                "WARNING:nest.signals:Monitoring signal not written name=sign_in",
                "WARNING:nest.signals:Monitoring signal not written name=?",
            ],
        )


class EmitTests(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger("nest")
        saved = (logger.level, list(logger.handlers), logger.propagate)
        signal_level = logging.getLogger(signals.LOGGER_NAME).level

        def restore():
            logger.setLevel(saved[0])
            logger.handlers[:] = saved[1]
            logger.propagate = saved[2]
            logging.getLogger(signals.LOGGER_NAME).setLevel(signal_level)

        self.addCleanup(restore)

    def test_signals_are_written_at_info_whatever_the_log_level(self):
        with mock.patch.dict(os.environ, {"NEST_LOG_LEVEL": "WARNING"}):
            _logging.configure_logging()
        handler = next(
            h for h in logging.getLogger("nest").handlers if getattr(h, "_nest_console", False)
        )
        written = []
        with mock.patch.object(handler, "emit", lambda record: written.append(record)):
            logging.getLogger("nest.auth.web").info("not written at WARNING")
            signals.emit("pilot_approval", result="unavailable")
        self.assertEqual(
            [r.getMessage() for r in written], ["signal pilot_approval result=unavailable"]
        )
        # The line the monitor counts, exactly as the handler formats it.
        line = handler.format(written[0])
        self.assertEqual(monitor.parse_signal(line), "pilot_approval/result=unavailable")


class ClassificationTests(unittest.TestCase):
    def test_remote_call_cause(self):
        cause = signals.remote_call_cause
        self.assertEqual(REMOTE_APPLICATION_ERROR, "remote_application_error")
        self.assertEqual(cause("succeeded", None, False), "none")
        self.assertEqual(cause("cancelled", "cancelled_before_sbatch", False), "none")
        self.assertEqual(cause("failed", REMOTE_APPLICATION_ERROR, False), "application")
        # The function raising wins over a build record, which then cannot have failed.
        self.assertEqual(cause("failed", REMOTE_APPLICATION_ERROR, True), "application")
        self.assertEqual(cause("failed", "slurm_job_failed", True), "environment_build")
        self.assertEqual(cause("failed", "slurm_job_failed", False), "platform")
        self.assertEqual(cause("failed", None, False), "platform")

    def test_build_side_comes_from_the_recorded_reason_only(self):
        operator = f"Environment build failed{OPERATOR_SIDE_BUILD_REASON}"
        self.assertEqual(build_failure_side("succeeded", None), "none")
        self.assertEqual(build_failure_side("failed", operator), "operator")
        node = f"Environment build failed{BUILD_NODE_FAILED_REASON}"
        self.assertEqual(build_failure_side("failed", node), "operator")
        self.assertEqual(build_failure_side("failed", f"{node}."), "user")
        self.assertEqual(build_failure_side("failed", "uv sync failed"), "user")
        self.assertEqual(build_failure_side("failed", None), "user")
        # Text that only mentions the operator-side wording is not attributed.
        self.assertEqual(build_failure_side("failed", f"{operator} and then user output"), "user")


class PilotApprovalTests(unittest.TestCase):
    def check(self, hosted_profile, answer):
        def is_approved(user_id):
            if isinstance(answer, Exception):
                raise answer
            return answer

        handler = SimpleNamespace(
            app=SimpleNamespace(
                connect=SimpleNamespace(hosted_profile=hosted_profile),
                pilot=SimpleNamespace(is_approved=is_approved),
            )
        )
        who = SimpleNamespace(user_id="u-1")
        with self.assertLogs(signals.LOGGER_NAME, "INFO") as logs:
            logging.getLogger(signals.LOGGER_NAME).info("marker")
            result = _Handler._pilot_approved(cast(Any, handler), cast(Any, who))
        return result, [r.getMessage() for r in logs.records[1:]]

    def test_each_result_is_signalled_without_the_user(self):
        self.assertEqual(
            self.check("pilot", True), (True, ["signal pilot_approval result=approved"])
        )
        self.assertEqual(
            self.check("pilot", False), (False, ["signal pilot_approval result=not_approved"])
        )
        self.assertEqual(
            self.check("pilot", DatabaseError("down")),
            (None, ["signal pilot_approval result=unavailable"]),
        )
        # Not offered here: nothing is checked, nothing is signalled.
        self.assertEqual(self.check("off", True), (False, []))


if __name__ == "__main__":
    unittest.main()
