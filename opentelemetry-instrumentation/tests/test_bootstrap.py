# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0
# type: ignore

from io import StringIO
from random import sample
from unittest import TestCase
from unittest.mock import call, patch

from packaging.markers import default_environment
from packaging.requirements import Requirement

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


class TestGenAIBootstrap(TestCase):
    def test_detects_released_instrumentations(self) -> None:
        installed = {
            "agno": "2.4.0",
            "anthropic": "0.90.0",
            "boto3": "1.42.0",
            "dspy": "3.3.0",
            "google-genai": "2.0.0",
            "langchain": "1.0.0",
            "langchain-core": "1.0.0",
            "llama-index-core": "0.14.20",
            "llama-index-instrumentation": "0.4.3",
            "llama-index-workflows": "2.25.0",
            "openai": "2.0.0",
            "openai-agents": "0.8.0",
            "portkey-ai": "2.0.0",
            "qwen-agent": "0.0.30",
            "qwenpaw": "1.1.0",
            "smolagents": "1.25.0",
        }

        def installed_version(package: str) -> str:
            if package not in installed:
                raise bootstrap.PackageNotFoundError(package)
            return installed[package]

        environment = {**default_environment(), "python_version": "3.12"}
        with (
            patch.object(bootstrap, "version", side_effect=installed_version),
            patch("packaging.markers.default_environment", return_value=environment),
        ):
            detected = list(bootstrap._find_installed_libraries([], libraries))

        self.assertCountEqual(
            [Requirement(requirement).name for requirement in detected],
            [
                "opentelemetry-instrumentation-boto3sqs",
                "opentelemetry-instrumentation-genai-agno",
                "opentelemetry-instrumentation-genai-anthropic",
                "opentelemetry-instrumentation-genai-bedrock",
                "opentelemetry-instrumentation-genai-dspy",
                "opentelemetry-instrumentation-genai-langchain",
                "opentelemetry-instrumentation-genai-llama-index",
                "opentelemetry-instrumentation-genai-openai",
                "opentelemetry-instrumentation-genai-openai-agents",
                "opentelemetry-instrumentation-genai-portkey",
                "opentelemetry-instrumentation-genai-qwen-agent",
                "opentelemetry-instrumentation-genai-qwenpaw",
                "opentelemetry-instrumentation-genai-smolagents",
                "opentelemetry-instrumentation-google-genai",
            ],
        )

    def test_requires_all_llama_index_dependencies(self) -> None:
        entry = next(
            lib
            for lib in libraries
            if lib["instrumentation"].startswith("opentelemetry-instrumentation-genai-llama-index==")
        )

        def installed_version(package: str) -> str:
            if package == "llama-index-core":
                return "0.14.20"
            raise bootstrap.PackageNotFoundError(package)

        with patch.object(bootstrap, "version", side_effect=installed_version):
            self.assertEqual(list(bootstrap._find_installed_libraries([], [entry])), [])

    def test_honors_library_marker(self) -> None:
        requirement = "qwenpaw >= 1.1.0; python_version < '3.14'"
        environment = {**default_environment(), "python_version": "3.14"}
        with (
            patch.object(bootstrap, "version", return_value="1.1.0"),
            patch("packaging.markers.default_environment", return_value=environment),
        ):
            self.assertFalse(bootstrap._is_installed(requirement))

    def test_accepts_one_alternative_dependency(self) -> None:
        entry = {
            "instrumentation": "instrument-example==1.0",
            "instruments": ["example-core>=1"],
            "instruments_any": ["example-sync>=1", "example-async>=1"],
        }

        def installed_version(package: str) -> str:
            if package in ("example-core", "example-async"):
                return "1.0"
            raise bootstrap.PackageNotFoundError(package)

        with patch.object(bootstrap, "version", side_effect=installed_version):
            self.assertEqual(list(bootstrap._find_installed_libraries([], [entry])), ["instrument-example==1.0"])

    def test_checks_library_version_bounds(self) -> None:
        for version, supported in [("0.9", False), ("1.5", True), ("2.0", False)]:
            with self.subTest(version=version), patch.object(bootstrap, "version", return_value=version):
                self.assertEqual(bootstrap._is_installed("example>=1,<2"), supported)

    def test_skips_instrumentation_with_incompatible_python(self) -> None:
        entries = [
            {"library": "example", "instrumentation": "instrument-example==1.0", "requires_python": ">=3.12"},
        ]
        with patch.object(bootstrap, "python_version", return_value="3.11.9"):
            self.assertEqual(list(bootstrap._find_installed_libraries([], entries)), [])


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
