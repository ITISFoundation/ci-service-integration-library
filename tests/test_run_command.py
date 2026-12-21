import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from docker_publisher_osparc_services import cli, http_interface
from docker_publisher_osparc_services.failures import (
    FailureCategory,
    RepoFailure,
)
from docker_publisher_osparc_services.http_interface import (
    GreenCIMissingError,
    GreenRunNotVisibleYetError,
)


def _repo(name):
    return SimpleNamespace(
        repo=name,
        http_url_to_repo=name,
        secrets=lambda: [],
        branch="main",
        registry=SimpleNamespace(
            skip_images=[], local_to_test={}, test_to_release={}, target="reg"
        ),
        ci_stage_test_script=None,
        pre_docker_build_hooks=[],
    )


class _DummyPipelineGenerator:
    def __init__(self):
        self.added = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def add_pipeline_from(self, pipeline_config, env_vars):
        self.added.append(pipeline_config)


@pytest.fixture
def harness(monkeypatch, tmp_path):
    # patches every collaborator run_command resolves from the cli module
    monkeypatch.chdir(tmp_path)
    calls = {"ci": [], "clone": []}

    def setup(
        repos,
        *,
        branch_hashes=None,
        ci_outcomes=None,
        images_by_repo=None,
        branch_hash_error=None,
    ):
        cfg = SimpleNamespace(registries={}, repositories=repos)
        monkeypatch.setattr(
            cli, "ConfigModel", SimpleNamespace(from_cfg_path=lambda path: cfg)
        )
        monkeypatch.setattr(cli, "PipelineGenerator", _DummyPipelineGenerator)

        async def get_branch_hash(repo_model):
            if branch_hash_error == repo_model.repo:
                raise RuntimeError("git ls-remote blew up")
            return branch_hashes[repo_model.repo]

        async def did_ci_pass(repo_model, branch_hash):
            calls["ci"].append(repo_model.repo)
            outcome = ci_outcomes[repo_model.repo]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        async def clone_repo(repo_model):
            calls["clone"].append(repo_model.repo)

        async def assemble_compose(repo_model):
            return None

        def fetch_images(repo_model):
            return (images_by_repo or {}).get(repo_model.repo, [])

        monkeypatch.setattr(cli, "get_branch_hash", get_branch_hash)
        monkeypatch.setattr(cli, "did_ci_pass", did_ci_pass)
        monkeypatch.setattr(cli, "clone_repo", clone_repo)
        monkeypatch.setattr(cli, "assemble_compose", assemble_compose)
        monkeypatch.setattr(
            cli, "fetch_images_from_compose_spec", fetch_images
        )
        return calls

    return setup


def test_all_repos_processed_and_failures_collected(harness):
    repos = [_repo(f"repo{i}") for i in (1, 2, 3)]
    calls = harness(
        repos,
        branch_hashes={f"repo{i}": f"hash{i}" for i in (1, 2, 3)},
        ci_outcomes={
            "repo1": GreenCIMissingError(
                repo_url="u", target_brach="main", branch_hash="hash1"
            ),
            "repo2": False,
            "repo3": True,
        },
    )

    failures = asyncio.run(cli.run_command(Path("config.yaml"), legacy_escape=False))

    assert calls["ci"] == ["repo1", "repo2", "repo3"]
    assert calls["clone"] == ["repo3"]
    assert [f.repo for f in failures] == ["repo1", "repo2"]
    assert [f.category for f in failures] == [
        FailureCategory.CI_MISSING,
        FailureCategory.CI_FAILED,
    ]
    assert failures[0].branch_hash == "hash1"
    assert failures[1].branch_hash == "hash2"
    assert failures[1].reason == "CI run exists but is not green"

    report = json.loads(Path("failures.json").read_text())
    assert [entry["category"] for entry in report] == ["CI_MISSING", "CI_FAILED"]
    assert [entry["repo"] for entry in report] == ["repo1", "repo2"]


def test_no_failures_writes_no_report(harness):
    harness(
        [_repo("repo1")],
        branch_hashes={"repo1": "h1"},
        ci_outcomes={"repo1": True},
    )

    failures = asyncio.run(cli.run_command(Path("config.yaml"), legacy_escape=False))

    assert failures == []
    assert not Path("failures.json").exists()


def test_failure_repo_and_reason_never_carry_credentials(harness, monkeypatch):
    repo = SimpleNamespace(
        repo="https://oauth2:sup3rt0ken@gitlab.com/org/repo.git",
        http_url_to_repo="https://gitlab.com/org/repo.git",
        secrets=lambda: ["sup3rt0ken"],
        branch="main",
        registry=SimpleNamespace(
            skip_images=[], local_to_test={}, test_to_release={}, target="reg"
        ),
        ci_stage_test_script=None,
        pre_docker_build_hooks=[],
    )
    harness([repo], branch_hashes={}, ci_outcomes={})

    async def failing_get_branch_hash(repo_model):
        raise RuntimeError(f"could not read from {repo_model.repo}")

    monkeypatch.setattr(cli, "get_branch_hash", failing_get_branch_hash)

    failures = asyncio.run(
        cli.run_command(Path("config.yaml"), legacy_escape=False)
    )

    assert len(failures) == 1
    assert failures[0].repo == "https://gitlab.com/org/repo.git"
    assert "sup3rt0ken" not in failures[0].repo
    assert "sup3rt0ken" not in failures[0].reason


def test_branch_hash_none_when_get_branch_hash_fails(harness):
    harness(
        [_repo("repo1")],
        branch_hashes={},
        ci_outcomes={},
        branch_hash_error="repo1",
    )

    failures = asyncio.run(cli.run_command(Path("config.yaml"), legacy_escape=False))

    assert len(failures) == 1
    assert failures[0].branch_hash is None
    assert failures[0].category is FailureCategory.BUILD_SETUP


def test_image_missing_from_local_to_test_is_config_failure(harness):
    harness(
        [_repo("repo1")],
        branch_hashes={"repo1": "h1"},
        ci_outcomes={"repo1": True},
        images_by_repo={"repo1": ["simcore/services/dynamic/img:1.0"]},
    )

    failures = asyncio.run(cli.run_command(Path("config.yaml"), legacy_escape=False))

    assert [f.category for f in failures] == [FailureCategory.CONFIG]
    assert "local_to_test" in failures[0].reason


def test_main_exits_with_1_when_failures(monkeypatch):
    async def fake_run_command(config, legacy_escape, failures_report):
        return [
            RepoFailure(
                repo="r",
                branch="main",
                branch_hash=None,
                category=FailureCategory.BUILD_SETUP,
                reason="boom",
            )
        ]

    monkeypatch.setattr(cli, "run_command", fake_run_command)

    result = CliRunner().invoke(cli.main, ["config.yaml"])

    assert result.exit_code == 1


def test_main_exits_with_0_without_failures(monkeypatch):
    async def fake_run_command(config, legacy_escape, failures_report):
        return []

    monkeypatch.setattr(cli, "run_command", fake_run_command)

    result = CliRunner().invoke(cli.main, ["config.yaml"])

    assert result.exit_code == 0


def _gitlab_repo():
    return SimpleNamespace(
        http_url_to_repo="https://gitlab.com/org/repo",
        address="https://gitlab.com/org/repo.git",
        branch="main",
        gitlab=SimpleNamespace(personal_access_token=SecretStr("tok")),
    )


def test_gitlab_no_pipelines_raises_green_ci_missing(monkeypatch):
    async def fake_project_id(repo_model):
        return "42"

    async def fake_request(url, *, headers):
        return []

    monkeypatch.setattr(http_interface, "_gitlab_get_project_id", fake_project_id)
    monkeypatch.setattr(http_interface, "_gitlab_request", fake_request)

    with pytest.raises(GreenCIMissingError):
        asyncio.run(
            http_interface.gitlab_did_last_repo_run_pass(_gitlab_repo(), "hash")
        )


def test_gitlab_red_pipeline_returns_false(monkeypatch):
    async def fake_project_id(repo_model):
        return "42"

    async def fake_request(url, *, headers):
        return [{"id": 7, "status": "failed"}]

    monkeypatch.setattr(http_interface, "_gitlab_get_project_id", fake_project_id)
    monkeypatch.setattr(http_interface, "_gitlab_request", fake_request)

    result = asyncio.run(
        http_interface.gitlab_did_last_repo_run_pass(_gitlab_repo(), "hash")
    )

    assert result is False


def _github_repo():
    return SimpleNamespace(
        http_url_to_repo="https://github.com/org/repo.git",
        branch="main",
        github=SimpleNamespace(github_token=SecretStr("tok")),
    )


def test_github_run_present_but_not_green_returns_false(monkeypatch):
    async def no_green_run(repo_path, headers, branch, branch_hash):
        raise GreenRunNotVisibleYetError(branch_hash)

    async def scan(repo_path, headers, branch, branch_hash, matches):
        # a run for this commit exists but was not green
        run = {"head_commit": {"id": branch_hash}, "head_branch": branch}
        return run if matches(run, branch, branch_hash) else None

    monkeypatch.setattr(http_interface, "_github_find_green_run", no_green_run)
    monkeypatch.setattr(http_interface, "_github_scan_pages", scan)

    result = asyncio.run(
        http_interface.github_did_last_repo_run_pass(_github_repo(), "hash")
    )

    assert result is False


def test_github_run_vanished_raises_green_ci_missing(monkeypatch):
    async def no_green_run(repo_path, headers, branch, branch_hash):
        raise GreenRunNotVisibleYetError(branch_hash)

    async def scan(repo_path, headers, branch, branch_hash, matches):
        return None

    monkeypatch.setattr(http_interface, "_github_find_green_run", no_green_run)
    monkeypatch.setattr(http_interface, "_github_scan_pages", scan)

    with pytest.raises(GreenCIMissingError):
        asyncio.run(
            http_interface.github_did_last_repo_run_pass(_github_repo(), "hash")
        )
