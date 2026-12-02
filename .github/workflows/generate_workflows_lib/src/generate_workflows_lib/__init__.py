from collections import defaultdict
from pathlib import Path
from re import compile as re_compile

from jinja2 import Environment, FileSystemLoader
from tox.config.cli.parse import get_options
from tox.config.sets import CoreConfigSet
from tox.config.source.tox_ini import ToxIni
from tox.session.state import State

_tox_test_env_regex = re_compile(
    r"(?P<python_version>py\w+)-test-"
    r"(?P<name>[-\w]+\w)-?(?P<test_requirements>\d+)?"
)
_tox_lint_env_regex = re_compile(r"lint-(?P<name>[-\w]+)")
_tox_contrib_env_regex = re_compile(r"py310-test-(?P<name>[-\w]+\w)-?(?P<contrib_requirements>\d+)?")


def get_tox_envs(tox_ini_path: Path) -> list:
    tox_ini = ToxIni(tox_ini_path)

    conf = State(get_options(), []).conf

    tox_section = next(tox_ini.sections())

    core_config_set = CoreConfigSet(conf, tox_section, tox_ini_path.parent, tox_ini_path)

    (
        core_config_set.loaders.extend(
            tox_ini.get_loaders(
                tox_section,
                base=[],
                override_map=defaultdict(list, {}),
                conf=core_config_set,
            )
        )
    )

    return core_config_set.load("env_list")


def _get_pr_tox_envs(tox_envs: list) -> set:
    """Return the test envs that run on pull requests.

    For each test variant (the tox env without its Python factor), only PyPy
    and the oldest and newest CPython versions run on pull requests. The
    remaining CPython versions only run in the merge queue.
    """
    variant_tox_envs = defaultdict(list)
    pr_tox_envs = set()

    for tox_env in tox_envs:
        tox_test_env_match = _tox_test_env_regex.match(tox_env)
        if tox_test_env_match is None:
            continue

        python_version = tox_test_env_match.group("python_version")
        if python_version == "pypy3":
            pr_tox_envs.add(tox_env)
            continue

        variant = tox_env.split("-", 1)[1]
        variant_tox_envs[variant].append((int(python_version[2:]), tox_env))

    for versioned_tox_envs in variant_tox_envs.values():
        pr_tox_envs.add(min(versioned_tox_envs)[1])
        pr_tox_envs.add(max(versioned_tox_envs)[1])

    return pr_tox_envs


def get_test_job_datas(tox_envs: list, operating_systems: list) -> list:
    os_alias = {"ubuntu-latest": "Ubuntu", "windows-latest": "Windows"}

    python_version_alias = {
        "pypy3": "pypy-3.10",
        "py310": "3.10",
        "py311": "3.11",
        "py312": "3.12",
        "py313": "3.13",
        "py314": "3.14",
        "py315": "3.15",
    }

    pr_tox_envs = _get_pr_tox_envs(tox_envs)

    test_job_datas = []

    for operating_system in operating_systems:
        for tox_env in tox_envs:
            tox_test_env_match = _tox_test_env_regex.match(tox_env)

            if tox_test_env_match is None:
                continue

            groups = tox_test_env_match.groupdict()

            aliased_python_version = python_version_alias[groups["python_version"]]
            tox_env = tox_test_env_match.string

            test_requirements = groups["test_requirements"]

            if test_requirements is None:
                test_requirements = " "

            else:
                test_requirements = f"-{test_requirements} "

            test_job_datas.append(
                {
                    "name": f"{tox_env}_{operating_system}",
                    "ui_name": (
                        f"{groups['name']}{test_requirements}{aliased_python_version} {os_alias[operating_system]}"
                    ),
                    "python_version": aliased_python_version,
                    "tox_env": tox_env,
                    "os": operating_system,
                    "run_on_pr": tox_env in pr_tox_envs,
                }
            )

    return test_job_datas


def get_lint_job_datas(tox_envs: list) -> list:
    lint_job_datas = []

    for tox_env in tox_envs:
        tox_lint_env_match = _tox_lint_env_regex.match(tox_env)

        if tox_lint_env_match is None:
            continue

        tox_env = tox_lint_env_match.string

        lint_job_datas.append(
            {
                "name": f"{tox_env}",
                "ui_name": f"{tox_lint_env_match.groupdict()['name']}",
                "tox_env": tox_env,
            }
        )

    return lint_job_datas


def get_contrib_job_datas(tox_envs: list) -> list:
    contrib_job_datas = []

    for tox_env in tox_envs:
        tox_contrib_env_match = _tox_contrib_env_regex.match(tox_env)

        if tox_contrib_env_match is None:
            continue

        groups = tox_contrib_env_match.groupdict()

        tox_env = tox_contrib_env_match.string

        contrib_requirements = groups["contrib_requirements"]

        if contrib_requirements is None:
            contrib_requirements = " "

        else:
            contrib_requirements = f"-{contrib_requirements} "

        contrib_job_datas.append(
            {
                "ui_name": (f"{groups['name']}{contrib_requirements}"),
                "tox_env": tox_env,
            }
        )

    return contrib_job_datas


def get_misc_job_datas(tox_envs: list) -> list:
    misc_job_datas = []

    _tox_benchmark_env_regex = re_compile(r"benchmark.+")

    for tox_env in tox_envs:
        if (
            _tox_test_env_regex.match(tox_env) is not None
            or _tox_lint_env_regex.match(tox_env) is not None
            or _tox_contrib_env_regex.match(tox_env) is not None
            or _tox_benchmark_env_regex.match(tox_env) is not None
        ):
            continue

        misc_job_datas.append(tox_env)

    return misc_job_datas


def _generate_workflow(
    job_datas: list,
    name: str,
    workflow_directory_path: Path,
    file_name: str | None = None,
    **template_variables,
) -> None:
    env = Environment(loader=FileSystemLoader(Path(__file__).parent))
    with open(workflow_directory_path.joinpath(f"{file_name or name}.yml"), "w") as yml_file:
        yml_file.write(
            env.get_template(f"{name}.yml.j2").render(
                job_datas=job_datas,
                **template_variables,
            )
        )
        yml_file.write("\n")


# GitHub fails a run on every push and pull request for a workflow file larger
# than 500 KB, even for one that is only called by another workflow:
# https://docs.github.com/en/actions/reference/limits#workflow-file-size
# A test job takes about 850 bytes, so the test jobs are split over workflow
# files of at most 400 jobs, about 340 KB, which leaves room for the jobs to
# grow by almost half: a single change to the template made them 20% larger.
_MAX_TEST_JOBS_PER_WORKFLOW = 400
_test_workflow_file_regex = re_compile(r"test_\d+\.yml")


def generate_test_workflow(tox_ini_path: Path, workflow_directory_path: Path, *operating_systems) -> list[str]:
    job_datas = get_test_job_datas(get_tox_envs(tox_ini_path), operating_systems)

    # Remove the files of a previous run, which may have needed more of them.
    for path in workflow_directory_path.iterdir():
        if _test_workflow_file_regex.fullmatch(path.name):
            path.unlink()

    test_workflows = []

    for file_number, start in enumerate(range(0, len(job_datas), _MAX_TEST_JOBS_PER_WORKFLOW)):
        test_workflow = f"test_{file_number}"
        _generate_workflow(
            job_datas[start : start + _MAX_TEST_JOBS_PER_WORKFLOW],
            "test",
            workflow_directory_path,
            file_name=test_workflow,
            file_number=file_number,
        )
        test_workflows.append(test_workflow)

    return test_workflows


def generate_lint_workflow(
    tox_ini_path: Path,
    workflow_directory_path: Path,
) -> None:
    _generate_workflow(
        get_lint_job_datas(get_tox_envs(tox_ini_path)),
        "lint",
        workflow_directory_path,
    )


def generate_contrib_workflow(
    workflow_directory_path: Path,
) -> None:
    _generate_workflow(
        get_contrib_job_datas(get_tox_envs(Path(__file__).parent.joinpath("tox.ini"))),
        "core_contrib_test",
        workflow_directory_path,
    )


def generate_misc_workflow(
    tox_ini_path: Path,
    workflow_directory_path: Path,
) -> None:
    _generate_workflow(
        get_misc_job_datas(get_tox_envs(tox_ini_path)),
        "misc",
        workflow_directory_path,
    )


def generate_ci_workflow(
    workflow_directory_path: Path,
    test_workflows: list[str],
) -> None:
    with open(workflow_directory_path.joinpath("ci.yml"), "w") as ci_yml_file:
        ci_yml_file.write(
            Environment(loader=FileSystemLoader(Path(__file__).parent))
            .get_template("ci.yml.j2")
            .render(test_workflows=test_workflows)
        )
        ci_yml_file.write("\n")
