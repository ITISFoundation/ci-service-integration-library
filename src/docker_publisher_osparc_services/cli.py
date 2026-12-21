import asyncio
import sys
from pathlib import Path
from typing import List, Optional

import click

from . import __version__
from .exceptions import ImageNotMappedError, RegistryUnavailableError
from .gitlab_ci_setup.commands import (
    assemble_env_vars,
    get_commands_test_base,
    get_commands_push,
    get_commands_build_base,
    validate_commands_list,
)
from .gitlab_ci_setup.pipeline_config import PipelineConfig, PipelineGenerator
from .failures import (
    FailureCategory,
    RepoFailure,
    classify_exception,
    format_failures_table,
    reason_from_exception,
    write_failures_json,
)
from .http_interface import get_tags_for_repo
from .models import ConfigModel
from .operations import (
    assemble_compose,
    clone_repo,
    did_ci_pass,
    fetch_images_from_compose_spec,
    get_branch_hash,
)


async def run_command(
    config: Path,
    legacy_escape: bool,
    failures_report: Path = Path("failures.json"),
) -> List[RepoFailure]:
    cfg = ConfigModel.from_cfg_path(config)
    print(cfg)

    failures: List[RepoFailure] = []

    async with PipelineGenerator() as pipeline_generator:
        for repo_model in cfg.repositories:
            # one repo failing must not stop the remaining repos
            branch_hash: Optional[str] = None
            try:
                branch_hash = await get_branch_hash(repo_model)
                target = f"'{repo_model.repo}@{repo_model.branch}#{branch_hash}'"

                if not await did_ci_pass(repo_model, branch_hash):
                    print(f"CI FAILED for {target}, no build will be triggered!")
                    failures.append(
                        RepoFailure(
                            repo=repo_model.http_url_to_repo,
                            branch=repo_model.branch,
                            branch_hash=branch_hash,
                            category=FailureCategory.CI_FAILED,
                            reason="CI run exists but is not green",
                        )
                    )
                    continue

                print(f"CI OK for {target}")

                await clone_repo(repo_model)
                # invoke ooil to generate docker-compose.yml
                # extract tags from the images build in docker-compose.yaml
                # check if tags exist
                await assemble_compose(repo_model)
                images = fetch_images_from_compose_spec(repo_model)

                # check if image is present in repository
                # an exception on any image fails this repo only (fail-fast inside the repo)
                for image in images:
                    image_name, tag = image.split(":")

                    if image_name in repo_model.registry.skip_images:
                        print(
                            f"Skipping {image_name}, used as a dependency by other images"
                        )
                        continue

                    if image_name not in repo_model.registry.local_to_test:
                        raise ImageNotMappedError(
                            (
                                f"Image={image_name} expected to be defined in "
                                f"local_to_test={repo_model.registry.local_to_test}"
                            )
                        )
                    test_name = repo_model.registry.local_to_test[image_name]
                    release_name = repo_model.registry.test_to_release[test_name]
                    try:
                        tags = await get_tags_for_repo(
                            cfg.registries[repo_model.registry.target], release_name
                        )
                    except RegistryUnavailableError as exc:
                        print(f"[WARNING] Skipping image {image}: {exc}")
                        continue
                    print(
                        f"Checking tag '{tag}' for '{image}' was pushed at '{release_name}'. "
                        f"List of remote tags {[t for t in tags]}"
                    )

                    if tag not in tags:
                        print(f"Assembling pipeline for image {image}")
                        # write pipeline configuration here in the folder or append it as a result of this job
                        # just have some scripts to be generated with commands or something!
                        # how do I determine if there is a test stage?

                        # build commands validation
                        env_vars = assemble_env_vars(
                            repo_model=repo_model,
                            image_name=image_name,
                            registries=cfg.registries,
                            tag=tag,
                        )

                        build_commands = get_commands_build_base(
                            repo_model.pre_docker_build_hooks, legacy_escape
                        )
                        validate_commands_list(build_commands, env_vars)

                        # check if test stage is required
                        test_commands = None
                        if repo_model.ci_stage_test_script is not None:
                            # test commands assembly and validation
                            test_commands = (
                                get_commands_test_base()
                                + repo_model.ci_stage_test_script
                            )
                            validate_commands_list(test_commands, env_vars)

                        # deploy stage validation
                        push_commands = get_commands_push()
                        validate_commands_list(push_commands, env_vars)

                        pipeline_config = PipelineConfig(
                            target=image_name,
                            build=build_commands,
                            test=test_commands,
                            push=push_commands,
                        )
                        pipeline_config.write_config()
                        await pipeline_generator.add_pipeline_from(
                            pipeline_config, env_vars
                        )
                    else:
                        print(
                            f"No pipline will be generated, tag '{tag}' for image "
                            f"'{image}' already present."
                        )
            except Exception as exc:
                failures.append(
                    RepoFailure(
                        repo=repo_model.http_url_to_repo,
                        branch=repo_model.branch,
                        branch_hash=branch_hash,
                        category=classify_exception(exc),
                        reason=reason_from_exception(exc, repo_model.secrets()),
                    )
                )
                print(
                    f"[ERROR] Repo '{repo_model.http_url_to_repo}' failed: "
                    f"{reason_from_exception(exc, repo_model.secrets())}"
                )
                continue

        if failures:
            print(format_failures_table(failures))
            write_failures_json(failures, failures_report)
    return failures


@click.command()
@click.version_option(version=__version__)
@click.argument("config", type=Path)
@click.option(
    "--legacy-escape",
    is_flag=True,
    default=False,
    help="Enable legacy escape for ooil commands.",
)
@click.option(
    "--failures-report",
    type=Path,
    default=Path("failures.json"),
    help="Path of the JSON report collecting all per-repo failures.",
)
def main(
    config: Path,
    legacy_escape: bool = False,
    failures_report: Path = Path("failures.json"),
) -> None:
    """Interface to be used in CI"""
    failures = asyncio.run(run_command(config, legacy_escape, failures_report))
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
