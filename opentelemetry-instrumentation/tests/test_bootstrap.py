# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# type: ignore

from __future__ import annotations

from contextlib import AbstractContextManager
from io import StringIO
from random import sample
from unittest import TestCase
from unittest.mock import call, patch

from opentelemetry.instrumentation import bootstrap
from opentelemetry.instrumentation.bootstrap_gen import (
    default_instrumentations,
    libraries,
)
from opentelemetry.util._importlib_metadata import PackageNotFoundError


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
        self.mock_pip_install.assert_has_calls(
            [call(i) for i in self.installed_libraries],
            any_order=True,
        )
        self.mock_pip_check.assert_called_once()
        self.pkg_patcher.stop()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_can_override_available_libraries(self):
        bootstrap.run(libraries=[])
        self.mock_pip_install.assert_has_calls(
            [call(i) for i in default_instrumentations],
            any_order=True,
        )
        self.mock_pip_check.assert_called_once()

    @patch("sys.argv", ["bootstrap", "-a", "install"])
    def test_can_override_available_default_instrumentations(self):
        with patch(
            "opentelemetry.instrumentation.bootstrap._is_installed",
            return_value=True,
        ):
            bootstrap.run(default_instrumentations=[])
        self.mock_pip_install.assert_has_calls(
            [call(i) for i in self.installed_libraries],
            any_order=True,
        )
        self.mock_pip_check.assert_called_once()


class TestBootstrapMultiInstruments(TestCase):
    @staticmethod
    def _mock_installed_versions(installed: dict[str, str]) -> AbstractContextManager[object]:
        def fake_version(name: str) -> str:
            if name in installed:
                return installed[name]
            raise PackageNotFoundError(name)

        return patch(
            "opentelemetry.instrumentation.bootstrap.version",
            side_effect=fake_version,
        )

    def test_tortoiseorm_requires_all_instruments(self) -> None:
        tortoise_entry = next(lib["instrumentation"] for lib in libraries if "tortoiseorm" in lib["instrumentation"])
        flask_entry = next(lib["instrumentation"] for lib in libraries if "flask" in lib["instrumentation"])

        cases = [
            ("pydantic only", {"pydantic": "2.0.0"}, False, False),
            ("tortoise-orm only", {"tortoise-orm": "0.19.0"}, False, False),
            ("both installed", {"tortoise-orm": "0.19.0", "pydantic": "2.0.0"}, True, False),
            ("single string entry", {"flask": "3.0.0"}, False, True),
        ]
        for label, installed, expect_tortoise, expect_flask in cases:
            with self.subTest(label), self._mock_installed_versions(installed):
                found = list(bootstrap._find_installed_libraries([], libraries))
                self.assertEqual(found.count(tortoise_entry), 1 if expect_tortoise else 0)
                self.assertEqual(flask_entry in found, expect_flask)

    def test_find_installed_libraries_tuple_list_and_string(self) -> None:
        test_libraries = [
            {"library": "flask >= 1.0", "instrumentation": "otel-flask"},
            {"library": ("tortoise-orm >= 0.17.0", "pydantic >= 1.10.2"), "instrumentation": "otel-tortoise-tuple"},
            {"library": ["pkg-a >= 1.0", "pkg-b >= 2.0"], "instrumentation": "otel-list"},
            {"library": (), "instrumentation": "otel-empty"},
        ]
        cases = [
            ("none installed", {}, []),
            ("single string installed", {"flask": "3.0.0"}, ["otel-flask"]),
            ("tuple first only", {"tortoise-orm": "0.19.0"}, []),
            ("tuple second only", {"pydantic": "2.0.0"}, []),
            ("tuple both installed", {"tortoise-orm": "0.19.0", "pydantic": "2.0.0"}, ["otel-tortoise-tuple"]),
            ("list partial", {"pkg-a": "1.0.0"}, []),
            ("list both installed", {"pkg-a": "1.0.0", "pkg-b": "2.0.0"}, ["otel-list"]),
        ]
        for label, installed, expected in cases:
            with self.subTest(label), self._mock_installed_versions(installed):
                found = list(bootstrap._find_installed_libraries([], test_libraries))
                self.assertEqual(found, expected)
