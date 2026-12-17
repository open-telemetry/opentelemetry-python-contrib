# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# type: ignore

import json
import subprocess
import sys
from os import environ, getcwd
from os.path import abspath, dirname, join, pathsep
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from opentelemetry.environment_variables import OTEL_TRACES_EXPORTER
from opentelemetry.instrumentation import auto_instrumentation


class TestRun(TestCase):
    auto_instrumentation_path = dirname(abspath(auto_instrumentation.__file__))

    @classmethod
    def setUpClass(cls):
        cls.execl_patcher = patch("opentelemetry.instrumentation.auto_instrumentation.execl")
        cls.which_patcher = patch("opentelemetry.instrumentation.auto_instrumentation.which")

        cls.execl_patcher.start()
        cls.which_patcher.start()

    @classmethod
    def tearDownClass(cls):
        cls.execl_patcher.stop()
        cls.which_patcher.stop()

    @patch("sys.argv", ["instrument", ""])
    @patch.dict("os.environ", {"PYTHONPATH": ""})
    def test_empty(self):
        auto_instrumentation.run()
        self.assertEqual(
            environ["PYTHONPATH"],
            pathsep.join([self.auto_instrumentation_path, getcwd()]),
        )

    @patch("sys.argv", ["instrument", ""])
    @patch.dict("os.environ", {"PYTHONPATH": "abc"})
    def test_non_empty(self):
        auto_instrumentation.run()
        self.assertEqual(
            environ["PYTHONPATH"],
            pathsep.join([self.auto_instrumentation_path, getcwd(), "abc"]),
        )

    @patch("sys.argv", ["instrument", ""])
    @patch.dict(
        "os.environ",
        {"PYTHONPATH": pathsep.join(["abc", auto_instrumentation_path])},
    )
    def test_after_path(self):
        auto_instrumentation.run()
        self.assertEqual(
            environ["PYTHONPATH"],
            pathsep.join([self.auto_instrumentation_path, getcwd(), "abc"]),
        )

    @patch("sys.argv", ["instrument", ""])
    @patch.dict(
        "os.environ",
        {"PYTHONPATH": pathsep.join([auto_instrumentation_path, "abc", auto_instrumentation_path])},
    )
    def test_single_path(self):
        auto_instrumentation.run()
        self.assertEqual(
            environ["PYTHONPATH"],
            pathsep.join([self.auto_instrumentation_path, getcwd(), "abc"]),
        )


class TestExecl(TestCase):
    @patch("sys.argv", ["1", "2", "3"])
    @patch("opentelemetry.instrumentation.auto_instrumentation.which")
    @patch("opentelemetry.instrumentation.auto_instrumentation.execl")
    def test_execl(self, mock_execl, mock_which):  # pylint: disable=no-self-use
        mock_which.configure_mock(return_value="python")

        auto_instrumentation.run()

        mock_execl.assert_called_with("python", "python", "3")

    @patch("sys.platform", "win32")
    @patch(
        "sys.argv",
        ["instrument", "python", r"C:\My Temp\app.py", "arg with space", ""],
    )
    @patch("opentelemetry.instrumentation.auto_instrumentation.which")
    @patch("opentelemetry.instrumentation.auto_instrumentation.execl")
    def test_execl_quotes_args_on_windows(self, mock_execl, mock_which):  # pylint: disable=no-self-use
        mock_which.configure_mock(return_value=r"C:\Program Files\Python\python.exe")

        auto_instrumentation.run()

        mock_execl.assert_called_with(
            r"C:\Program Files\Python\python.exe",
            r'"C:\Program Files\Python\python.exe"',
            r'"C:\My Temp\app.py"',
            '"arg with space"',
            '""',
        )

    @patch("sys.platform", "linux")
    @patch("sys.argv", ["instrument", "python", "/my temp/app.py", "arg with space"])
    @patch("opentelemetry.instrumentation.auto_instrumentation.which")
    @patch("opentelemetry.instrumentation.auto_instrumentation.execl")
    def test_execl_does_not_quote_args_on_posix(self, mock_execl, mock_which):  # pylint: disable=no-self-use
        mock_which.configure_mock(return_value="/usr/bin/python")

        auto_instrumentation.run()

        mock_execl.assert_called_with(
            "/usr/bin/python",
            "/usr/bin/python",
            "/my temp/app.py",
            "arg with space",
        )

    def test_execl_preserves_args_with_spaces(self):
        expected_args = ["arg with space", "", 'quo"te', "trailing\\", "plain"]
        with TemporaryDirectory(suffix=" with space") as tmp_dir:
            script = join(tmp_dir, "app.py")
            with open(script, "w", encoding="utf-8") as script_file:
                script_file.write("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")

            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys\n"
                    "from opentelemetry.instrumentation.auto_instrumentation import run\n"
                    "sys.argv = ['instrument'] + sys.argv[1:]\n"
                    "run()\n",
                    sys.executable,
                    script,
                    *expected_args,
                ],
                capture_output=True,
                check=True,
                text=True,
                timeout=60,
            )

        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), expected_args)


class TestArgs(TestCase):
    @patch("opentelemetry.instrumentation.auto_instrumentation.execl")
    def test_exporter(self, _):  # pylint: disable=no-self-use
        with patch("sys.argv", ["instrument", "2"]):
            auto_instrumentation.run()
            self.assertIsNone(environ.get(OTEL_TRACES_EXPORTER))

        with patch(
            "sys.argv",
            ["instrument", "--traces_exporter", "jaeger", "1", "2"],
        ):
            auto_instrumentation.run()
            self.assertEqual(environ.get(OTEL_TRACES_EXPORTER), "jaeger")
