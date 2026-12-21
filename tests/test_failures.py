import json

from docker_publisher_osparc_services.exceptions import (
    ImageNotMappedError,
    RegistryUnavailableError,
)
from docker_publisher_osparc_services.failures import (
    MAX_REASON_LENGTH,
    FailureCategory,
    RepoFailure,
    classify_exception,
    format_failures_table,
    reason_from_exception,
    write_failures_json,
)
from docker_publisher_osparc_services.http_interface import GreenCIMissingError


def _failure(category, repo="repo"):
    return RepoFailure(
        repo=repo,
        branch="main",
        branch_hash="abc",
        category=category,
        reason="because",
    )


def test_classify_green_ci_missing_error():
    exc = GreenCIMissingError(repo_url="u", target_brach="main", branch_hash="h")
    assert classify_exception(exc) is FailureCategory.CI_MISSING


def test_classify_registry_unavailable_error():
    exc = RegistryUnavailableError("some/path", RuntimeError("down"))
    assert classify_exception(exc) is FailureCategory.REGISTRY


def test_classify_image_not_mapped_error():
    # the cli raises it where the image is missing from local_to_test
    exc = ImageNotMappedError("Image=x expected to be defined in local_to_test={}")
    assert classify_exception(exc) is FailureCategory.CONFIG


def test_image_not_mapped_error_is_a_value_error():
    assert isinstance(ImageNotMappedError("x"), ValueError)


def test_classify_unknown_exception_is_build_setup():
    assert classify_exception(RuntimeError("boom")) is FailureCategory.BUILD_SETUP


def test_reason_is_single_line_and_truncated():
    exc = RuntimeError("line1\nline2 " + "x" * (MAX_REASON_LENGTH + 200))
    reason = reason_from_exception(exc)
    assert "\n" not in reason
    assert len(reason) <= MAX_REASON_LENGTH
    assert reason.startswith("line1 line2")


def test_reason_redacts_secrets():
    exc = RuntimeError("clone failed for https://user:s3cr3t@gitlab.com/org/repo")
    reason = reason_from_exception(exc, secrets=["s3cr3t", ""])
    assert "s3cr3t" not in reason
    assert reason == "clone failed for https://user:***@gitlab.com/org/repo"


def test_reason_without_secrets_is_unchanged():
    exc = RuntimeError("boom")
    assert reason_from_exception(exc) == "boom"


def test_table_sorted_by_category_order_then_repo():
    failures = [
        _failure(FailureCategory.CONFIG, repo="b"),
        _failure(FailureCategory.CI_MISSING, repo="z"),
        _failure(FailureCategory.CI_MISSING, repo="a"),
        _failure(FailureCategory.CI_FAILED, repo="c"),
        _failure(FailureCategory.REGISTRY, repo="d"),
        _failure(FailureCategory.BUILD_SETUP, repo="e"),
    ]
    table = format_failures_table(failures)
    lines = table.splitlines()
    assert lines[0].split()[0] == "repo"
    repos_in_order = [line.split()[0] for line in lines[1:]]
    assert repos_in_order == ["a", "z", "c", "d", "e", "b"]


def test_table_has_expected_columns_and_values():
    table = format_failures_table([_failure(FailureCategory.CI_FAILED, repo="r1")])
    header, row = table.splitlines()
    assert header.split() == ["repo", "branch", "hash", "category", "reason"]
    assert row.split() == ["r1", "main", "abc", "CI_FAILED", "because"]


def test_table_shows_dash_for_missing_hash():
    failure = RepoFailure(
        repo="r1",
        branch="main",
        branch_hash=None,
        category=FailureCategory.BUILD_SETUP,
        reason="boom",
    )
    row = format_failures_table([failure]).splitlines()[1]
    assert row.split()[2] == "-"


def test_write_failures_json(tmp_path):
    path = tmp_path / "failures.json"
    write_failures_json(
        [
            _failure(FailureCategory.CI_FAILED, repo="b"),
            _failure(FailureCategory.CI_MISSING, repo="a"),
        ],
        path,
    )
    payload = json.loads(path.read_text())
    assert isinstance(payload, list)
    assert [entry["category"] for entry in payload] == ["CI_MISSING", "CI_FAILED"]
    assert payload[0] == {
        "repo": "a",
        "branch": "main",
        "branch_hash": "abc",
        "category": "CI_MISSING",
        "reason": "because",
    }
