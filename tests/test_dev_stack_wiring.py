import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TypedDict, cast

import pytest
from sqlalchemy.engine import make_url

from living_kb import dev_stack
from living_kb.config import Settings, settings


class StackInfo(TypedDict):
    project_name: str
    ports: dict[str, int]
    env: dict[str, str]


REQUIRED_COMPOSE_VARS = (
    "COMPOSE_PROJECT_NAME",
    "POSTGRES_PORT",
    "ADMINER_PORT",
    "INNGEST_PORT",
    "API_PORT",
)
SAMPLE_COMPOSE_PORTS = {
    "POSTGRES_PORT": 40001,
    "ADMINER_PORT": 40002,
    "INNGEST_PORT": 40003,
    "API_PORT": 40004,
}
SAMPLE_PROJECT_NAME = "living-kb-wiring-test"


def _clean_environment() -> dict[str, str]:
    environment = os.environ.copy()
    names = set(dev_stack.EXPLICIT_ENV_VARS) | {field.upper() for field in Settings.model_fields}
    for name in names:
        environment.pop(name, None)
    return environment


def _sample_compose_environment() -> dict[str, str]:
    environment = _clean_environment()
    environment["COMPOSE_PROJECT_NAME"] = SAMPLE_PROJECT_NAME
    for name, port in SAMPLE_COMPOSE_PORTS.items():
        environment[name] = str(port)
    return environment


def _commands(command_log: Path) -> list[str]:
    return command_log.read_text(encoding="utf-8").splitlines()


def _compose_prefix(worktree: Path, project: str) -> str:
    return (
        f"compose --project-directory {worktree} "
        f"-f {worktree}/infra/docker-compose.yml -p {project}"
    )


def _compose_config_args(worktree: Path) -> list[str]:
    return [
        "docker",
        "compose",
        "--project-directory",
        str(worktree),
        "-f",
        str(worktree / "infra/docker-compose.yml"),
        "config",
    ]


def _pytest_collect_args() -> list[str]:
    return [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider"]


@pytest.fixture
def linked_worktree(tmp_path: Path) -> Iterator[Path]:
    repo_root = Path(__file__).resolve().parents[1]
    main = tmp_path / "main"
    main.mkdir()
    for relative in (
        "Makefile",
        "infra/dev-stack.sh",
        "infra/docker-compose.yml",
        "infra/log-config.json",
        "living_kb/dev_stack.py",
        ".env.example",
    ):
        destination = main / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_root / relative, destination)
    subprocess.run(["git", "init", "-q", str(main)], check=True)
    subprocess.run(
        ["git", "-C", str(main), "config", "user.email", "wiring@example.test"], check=True
    )
    subprocess.run(["git", "-C", str(main), "config", "user.name", "Wiring Test"], check=True)
    subprocess.run(["git", "-C", str(main), "add", "."], check=True)
    subprocess.run(["git", "-C", str(main), "commit", "-qm", "fixture"], check=True)
    worker = tmp_path / "worker"
    subprocess.run(
        ["git", "-C", str(main), "worktree", "add", "-q", "--detach", str(worker), "HEAD"],
        check=True,
    )
    try:
        yield worker
    finally:
        subprocess.run(
            ["git", "-C", str(main), "worktree", "remove", "--force", str(worker)],
            check=False,
            capture_output=True,
        )


@pytest.fixture
def fake_tools(linked_worktree: Path, tmp_path: Path) -> tuple[Path, dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command_log = tmp_path / "commands.log"
    command_log.touch()
    real_bash = shutil.which("bash")
    real_docker = shutil.which("docker")
    assert real_bash is not None
    assert real_docker is not None
    (bin_dir / "bash").write_text(
        '#!/bin/bash\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\nexec "$REAL_BASH" "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "uv").write_text(
        '#!/bin/bash\nprintf "%s\\n" "$*" >> "$COMMAND_LOG"\n',
        encoding="utf-8",
    )
    (bin_dir / "docker").write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$*" >> "$COMMAND_LOG"\n'
        'if [[ " $* " == *" config "* ]]; then exec "$REAL_DOCKER" "$@"; fi\n',
        encoding="utf-8",
    )
    for shim in ("bash", "uv", "docker"):
        (bin_dir / shim).chmod(0o755)
    environment = _clean_environment()
    environment["PATH"] = f"{bin_dir}{os.pathsep}{environment.get('PATH', '')}"
    environment["COMMAND_LOG"] = str(command_log)
    environment["REAL_BASH"] = real_bash
    environment["REAL_DOCKER"] = real_docker
    environment["LIVING_KB_DEV_STACK_PYTHON"] = "python3"
    return linked_worktree, environment, command_log


def _run(worktree: Path, args: list[str], environment: dict[str, str]) -> str:
    result = subprocess.run(
        args, cwd=worktree, env=environment, capture_output=True, text=True, check=True
    )
    return result.stdout


def _stack_info(worktree: Path, environment: dict[str, str]) -> StackInfo:
    output = _run(
        worktree, ["python3", "-m", "living_kb.dev_stack", "--format", "json"], environment
    )
    return cast(StackInfo, json.loads(output))


def test_fresh_env_example_still_yields_derived_ports(linked_worktree: Path) -> None:
    example = (linked_worktree / ".env.example").read_text(encoding="utf-8")
    for key in dev_stack.EXPLICIT_ENV_VARS:
        assert re.search(rf"^{key}=", example, re.MULTILINE) is None
    shutil.copy2(linked_worktree / ".env.example", linked_worktree / ".env")

    info = _stack_info(linked_worktree, _clean_environment())

    assert info["project_name"] != "infra"
    assert info["ports"] != dev_stack.BASE_PORTS
    assert info["env"]["DATABASE_URL"].endswith(f"localhost:{info['ports']['postgres']}/living_kb")
    assert info["env"]["INNGEST_BASE_URL"] == f"http://localhost:{info['ports']['inngest']}"


def test_start_uses_the_derived_project_and_api_port(
    fake_tools: tuple[Path, dict[str, str], Path],
) -> None:
    worktree, environment, command_log = fake_tools
    info = _stack_info(worktree, environment)
    project = info["project_name"]
    api_port = info["ports"]["api"]

    _run(worktree, ["make", "start"], environment)

    assert _commands(command_log) == [
        "infra/dev-stack.sh start",
        f"{_compose_prefix(worktree, project)} up -d --wait",
        "run alembic upgrade head",
        "run uvicorn living_kb.api:app --reload --host 0.0.0.0 "
        f"--port {api_port} --log-config {worktree}/infra/log-config.json",
    ]


def test_stop_and_reset_target_only_the_derived_project(
    fake_tools: tuple[Path, dict[str, str], Path],
) -> None:
    worktree, environment, command_log = fake_tools
    project = _stack_info(worktree, environment)["project_name"]
    prefix = _compose_prefix(worktree, project)

    _run(worktree, ["make", "stop"], environment)
    _run(worktree, ["make", "reset"], environment)

    assert _commands(command_log) == [
        "infra/dev-stack.sh stop",
        f"{prefix} down",
        "infra/dev-stack.sh reset",
        f"{prefix} down -v --remove-orphans",
    ]


def test_compose_config_points_inngest_at_the_derived_api_port(
    fake_tools: tuple[Path, dict[str, str], Path],
) -> None:
    worktree, environment, command_log = fake_tools
    info = _stack_info(worktree, environment)
    project = info["project_name"]
    api_port = info["ports"]["api"]

    output = _run(worktree, ["make", "stack-plan"], environment)

    assert _commands(command_log) == [
        "infra/dev-stack.sh plan",
        f"{_compose_prefix(worktree, project)} config",
    ]
    lines = output.splitlines()
    assert f"project={project}" in lines
    assert f"compose=docker {_compose_prefix(worktree, project)}" in lines
    assert f"      - host.docker.internal:{api_port}/api/inngest" in lines
    assert not any("host.docker.internal:8000/api/inngest" in line for line in lines)


def test_make_test_goes_through_the_stack_wrapper(
    fake_tools: tuple[Path, dict[str, str], Path],
) -> None:
    worktree, environment, command_log = fake_tools

    _run(worktree, ["make", "test"], environment)

    assert _commands(command_log) == ["infra/dev-stack.sh test", "run pytest"]


def test_stack_env_is_regenerated_on_every_invocation(
    fake_tools: tuple[Path, dict[str, str], Path],
) -> None:
    worktree, environment, _ = fake_tools
    env_file = worktree / ".dev-stack.env"
    env_file.write_text("COMPOSE_PROJECT_NAME=stale\nAPI_PORT=59999\n", encoding="utf-8")
    info = _stack_info(worktree, environment)

    _run(worktree, ["make", "stack-env"], environment)
    expected = sorted(f"{key}={value}" for key, value in info["env"].items())
    assert sorted(env_file.read_text(encoding="utf-8").splitlines()) == expected

    env_file.unlink()
    _run(worktree, ["make", "stack-env"], environment)
    assert env_file.exists()


@pytest.mark.parametrize("missing", REQUIRED_COMPOSE_VARS)
def test_bare_compose_without_each_derived_value_fails(linked_worktree: Path, missing: str) -> None:
    environment = _sample_compose_environment()
    environment.pop(missing)

    result = subprocess.run(
        _compose_config_args(linked_worktree),
        cwd=linked_worktree,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr

    assert result.returncode != 0, f"bare compose succeeded without {missing}: {output}"
    assert f"{missing} is required" in output
    assert "make start" in output


@pytest.mark.parametrize("empty", REQUIRED_COMPOSE_VARS)
def test_bare_compose_with_each_derived_value_empty_fails(
    linked_worktree: Path, empty: str
) -> None:
    environment = _sample_compose_environment()
    environment[empty] = ""

    result = subprocess.run(
        _compose_config_args(linked_worktree),
        cwd=linked_worktree,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr

    assert result.returncode != 0, f"bare compose accepted an empty {empty}: {output}"
    assert f"{empty} is required" in output
    assert "make start" in output


def test_compose_with_derived_values_renders_the_worktree_stack(linked_worktree: Path) -> None:
    result = subprocess.run(
        _compose_config_args(linked_worktree),
        cwd=linked_worktree,
        env=_sample_compose_environment(),
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert f"name: {SAMPLE_PROJECT_NAME}" in lines
    assert f'        published: "{SAMPLE_COMPOSE_PORTS["POSTGRES_PORT"]}"' in lines
    assert f'        published: "{SAMPLE_COMPOSE_PORTS["ADMINER_PORT"]}"' in lines
    assert f'        published: "{SAMPLE_COMPOSE_PORTS["INNGEST_PORT"]}"' in lines
    assert f"      - host.docker.internal:{SAMPLE_COMPOSE_PORTS['API_PORT']}/api/inngest" in lines


@pytest.mark.parametrize("port_kind", ("adminer", "inngest", "api", "lower", "main", "high"))
def test_suite_refuses_a_database_url_from_another_stack(port_kind: str) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    plan = dev_stack.build_plan(repo_root)
    expected_port = plan.ports["postgres"]
    if port_kind in ("adminer", "inngest", "api"):
        wrong_port = plan.ports[port_kind]
    elif port_kind == "lower":
        wrong_port = expected_port - 1
    elif port_kind == "main":
        wrong_port = dev_stack.BASE_PORTS["postgres"]
    else:
        wrong_port = 40000
    if wrong_port == expected_port:
        pytest.skip(f"{port_kind} is the derived port in this checkout")

    wrong_url = (
        make_url(settings.database_url).set(port=wrong_port).render_as_string(hide_password=False)
    )
    environment = _clean_environment()
    environment["DATABASE_URL"] = wrong_url

    result = subprocess.run(
        _pytest_collect_args(),
        cwd=repo_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr
    expected_error = (
        f"ERROR: DATABASE_URL uses port {wrong_port}, but this worktree derives "
        f"POSTGRES_PORT={expected_port}. Run make start (or make test) so the "
        "suite uses this worktree's Postgres."
    )

    assert result.returncode != 0, f"suite accepted a URL on port {wrong_port}: {output}"
    assert expected_error in output.splitlines()
    assert "tests collected" not in output


def test_suite_refuses_an_unset_database_url(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    generated = repo_root / dev_stack.ENV_FILE_NAME
    backup = tmp_path / "dev-stack.env.backup"
    moved = generated.exists()
    if moved:
        shutil.move(str(generated), str(backup))
    try:
        result = subprocess.run(
            _pytest_collect_args(),
            cwd=repo_root,
            env=_clean_environment(),
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        if moved:
            shutil.move(str(backup), str(generated))

    output = result.stdout + result.stderr

    assert result.returncode != 0, f"suite accepted an unset DATABASE_URL: {output}"
    assert "DATABASE_URL is not set" in output
    assert "make start" in output
    assert "tests collected" not in output


def test_suite_accepts_a_database_url_on_the_derived_postgres_port() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    derived_port = dev_stack.build_plan(repo_root).ports["postgres"]
    derived_url = (
        make_url(settings.database_url).set(port=derived_port).render_as_string(hide_password=False)
    )
    environment = _clean_environment()
    environment["DATABASE_URL"] = derived_url

    result = subprocess.run(
        _pytest_collect_args(),
        cwd=repo_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = result.stdout + result.stderr

    assert result.returncode == 0, output
    assert "tests collected" in output
