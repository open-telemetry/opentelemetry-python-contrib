# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# type: ignore

from io import StringIO
from random import sample
from unittest import TestCase
from unittest.mock import call, patch

from opentelemetry.instrumentation import bootstrap
from opentelemetry.instrumentation.bootstrap_gen import (
    default_instrumentations,
    libraries,
)


def sample_packages(packages, rate):
    return sample(
        list(packages),
        int(len(packages) * rate),
    )


class TestBootstrap(TestCase):
    installed_libraries = {}
    installed_instrumentations = {}

    @classmethod
    def setUpClass(cls):
        cls.installed_libraries = sample_packages([lib["instrumentation"] for lib in libraries], 0.6)

        # treat 50% of sampled packages as pre-installed
        cls.installed_instrumentations = sample_packages(cls.installed_libraries, 0.5)

        cls.pkg_patcher = patch(
            "opentelemetry.instrumentation.bootstrap._find_installed_libraries",
            return_value=cls.installed_libraries,
        )

        cls.pip_install_patcher = patch(
            "opentelemetry.instrumentation.bootstrap._sys_pip_install",
        )
        cls.pip_check_patcher = patch(
            "opentelemetry.instrumentation.bootstrap._pip_check",
        )

    def setUp(self):
        super().setUp()
        self.mock_pip_check = self.pip_check_patcher.start()
        self.mock_pip_install = self.pip_install_patcher.start()

    def tearDown(self):
        super().tearDown()
        self.pip_check_patcher.stop()
        self.pip_install_patcher.stop()

    @patch("sys.argv", ["bootstrap", "-a", "pipenv"])
    def test_run_unknown_cmd(self):
        with self.assertRaises(SystemExit):
            bootstrap.run()

    @patch("sys.argv", ["bootstrap", "-a", "requirements"])
    def test_run_cmd_print(self):
        self.pkg_patcher.start()
        with patch("sys.stdout", new=StringIO()) as fake_out:
            bootstrap.run()
            self.assertEqual(
                fake_out.getvalue(),
                "\n".join(self.installed_libraries) + "\n",
            )
        self.pkg_patcher.stop()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_run_cmd_install(self):
        self.pkg_patcher.start()
        bootstrap.run()
        self.mock_pip_install.assert_called_once_with(self.installed_libraries)
        self.mock_pip_check.assert_called_once()
        self.pkg_patcher.stop()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_can_override_available_libraries(self):
        bootstrap.run(libraries=[])
        self.mock_pip_install.assert_called_once_with(list(default_instrumentations))
        self.mock_pip_check.assert_called_once()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_can_override_available_default_instrumentations(self):
        with patch(
            "opentelemetry.instrumentation.bootstrap._is_installed",
            return_value=True,
        ):
            bootstrap.run(default_instrumentations=[])
        expected = [lib["instrumentation"] for lib in libraries]
        self.mock_pip_install.assert_called_once_with(expected)
        self.mock_pip_check.assert_called_once()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_run_install_batch_failure_falls_back_per_package(self):
        self.pkg_patcher.start()
        # batched install fails, individual installs succeed
        self.mock_pip_install.side_effect = [
            RuntimeError("batch failed"),
            *([None] * len(self.installed_libraries)),
        ]
        bootstrap.run()
        expected_calls = [call(self.installed_libraries)] + [call([lib]) for lib in self.installed_libraries]
        self.assertEqual(
            self.mock_pip_install.call_args_list,
            expected_calls,
        )
        self.mock_pip_check.assert_called_once()
        self.pkg_patcher.stop()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_run_install_per_package_failure_raises(self):
        self.pkg_patcher.start()
        failed_lib = self.installed_libraries[0]

        def install_side_effect(packages):
            if packages == self.installed_libraries or packages == [failed_lib]:
                raise RuntimeError("install failed")

        self.mock_pip_install.side_effect = install_side_effect
        with self.assertRaises(RuntimeError) as ctx:
            bootstrap.run()
        self.assertIn(failed_lib, str(ctx.exception))
        # every remaining package was still attempted individually
        self.assertEqual(
            self.mock_pip_install.call_count,
            1 + len(self.installed_libraries),
        )
        self.mock_pip_check.assert_not_called()
        self.pkg_patcher.stop()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_run_install_with_nothing_to_install(self):
        with patch(
            "opentelemetry.instrumentation.bootstrap._find_installed_libraries",
            return_value=[],
        ):
            bootstrap.run()
        self.mock_pip_install.assert_not_called()
        self.mock_pip_check.assert_called_once()
