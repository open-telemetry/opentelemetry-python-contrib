# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import argparse
import logging
import sys
from subprocess import PIPE, Popen, SubprocessError, check_call

from packaging.requirements import Requirement

from opentelemetry.instrumentation.bootstrap_gen import (
    default_instrumentations as gen_default_instrumentations,
)
from opentelemetry.instrumentation.bootstrap_gen import (
    libraries as gen_libraries,
)
from opentelemetry.instrumentation.version import __version__
from opentelemetry.util._importlib_metadata import (
    PackageNotFoundError,
    version,
)

logger = logging.getLogger(__name__)


def _syscall(func):
    def wrapper(packages=None):
        try:
            if packages is None:
                return func()
            if not packages:
                return None
            return func(packages)
        except SubprocessError as exp:
            cmd = getattr(exp, "cmd", None)
            if cmd:
                msg = f'Error calling system command "{" ".join(cmd)}"'
            else:
                msg = "Error calling system command"
            if packages:
                msg = f'{msg} for packages "{", ".join(packages)}"'
            raise RuntimeError(msg)

    return wrapper


@_syscall
def _sys_pip_install(packages):
    # explicit upgrade strategy to override potential pip config
    # failures propagate (as RuntimeError via _syscall) so callers can
    # fall back or surface them instead of silently installing nothing
    check_call(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-U",
            "--upgrade-strategy",
            "only-if-needed",
            *packages,
        ]
    )


def _pip_check(libraries):
    """Ensures none of the instrumentations have dependency conflicts.
    Clean check reported as:
    'No broken requirements found.'
    Dependency conflicts are reported as:
    'opentelemetry-instrumentation-flask 1.0.1 has requirement opentelemetry-sdk<2.0,>=1.0, but you have opentelemetry-sdk 0.5.'
    To not be too restrictive, we'll only check for relevant packages.
    """
    with Popen([sys.executable, "-m", "pip", "check"], stdout=PIPE) as check_pipe:
        pip_check = check_pipe.communicate()[0].decode()
        pip_check_lower = pip_check.lower()
    for package_tup in libraries:
        for package in package_tup:
            if package.lower() in pip_check_lower:
                raise RuntimeError(f"Dependency conflict found: {pip_check}")


def _is_installed(req):
    req = Requirement(req)

    try:
        dist_version = version(req.name)
    except PackageNotFoundError:
        return False

    if not req.specifier.filter(dist_version):
        logger.warning(
            "instrumentation for package %s is available but version %s is installed. Skipping.",
            req,
            dist_version,
        )
        return False
    return True


def _find_installed_libraries(default_instrumentations, libraries):
    yield from default_instrumentations

    for lib in libraries:
        if _is_installed(lib["library"]):
            yield lib["instrumentation"]


def _run_requirements(default_instrumentations, libraries):
    logger.setLevel(logging.ERROR)
    print("\n".join(_find_installed_libraries(default_instrumentations, libraries)))


def _run_install(default_instrumentations, libraries):
    libs = list(_find_installed_libraries(default_instrumentations, libraries))
    if libs:
        try:
            _sys_pip_install(libs)
        except RuntimeError:
            # Batching is all-or-nothing: one unresolvable requirement
            # makes pip reject every package. Fall back to installing
            # packages individually so the rest still install.
            failed = []
            for lib in libs:
                try:
                    _sys_pip_install([lib])
                except RuntimeError:
                    failed.append(lib)
            if failed:
                raise RuntimeError(f"Failed to install instrumentations: {', '.join(failed)}")
    _pip_check(libraries)


def run(
    default_instrumentations: list | None = None,
    libraries: list | None = None,
) -> None:
    action_install = "install"
    action_requirements = "requirements"

    parser = argparse.ArgumentParser(
        description="""
        opentelemetry-bootstrap detects installed libraries and automatically
        installs the relevant instrumentation packages for them.
        """
    )
    parser.add_argument(
        "--version",
        help="print version information",
        action="version",
        version="%(prog)s " + __version__,
    )
    parser.add_argument(
        "-a",
        "--action",
        choices=[action_install, action_requirements],
        default=action_requirements,
        help="""
        install - uses pip to install the new requirements using to the
                  currently active site-package.
        requirements - prints out the new requirements to stdout. Action can
                       be piped and appended to a requirements.txt file.
        """,
    )
    args = parser.parse_args()

    if libraries is None:
        libraries = gen_libraries

    if default_instrumentations is None:
        default_instrumentations = gen_default_instrumentations

    cmd = {
        action_install: _run_install,
        action_requirements: _run_requirements,
    }[args.action]
    cmd(default_instrumentations, libraries)
