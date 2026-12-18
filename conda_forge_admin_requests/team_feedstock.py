"""Create a placeholder feedstock that backs a multi-feedstock maintenance team.

Maintenance teams (``conda-forge/<scope>-packagers``) co-maintain several feedstocks
and are listed in their ``extra.recipe-maintainers``. Their membership is managed like
any other feedstock team, through a placeholder ``<scope>-packagers-feedstock`` whose
recipe is skipped on every platform. That feedstock never builds or uploads anything:

- every build is skipped, so the rerender produces no CI jobs;
- no CI provider is registered and no feedstock token or staging token is created,
  so uploads would fail validation even if ``skip`` was removed later;
- no output is registered in ``conda-forge/feedstock-outputs``;
- bot version updates are disabled.

Once the feedstock is pushed, conda-forge-webservices creates (or adopts) the team
and keeps it in sync with ``extra.recipe-maintainers``, as for any other feedstock.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import textwrap
from datetime import UTC, datetime

import github
from conda_forge_metadata.feedstock_outputs import sharded_path as _get_sharded_path
from ruamel.yaml import YAML

import requests

from .utils import GH_ORG, write_secrets_to_files

ACTION = "create_team_feedstock"
TEAM_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
GITHUB_USERNAME_RE = re.compile(r"^[A-Za-z0-9](-?[A-Za-z0-9])*$")
DISCUSSION_URL_PREFIX = "https://github.com/conda-forge/"


def _validate(request):
    """Static checks that don't depend on the state of the organization."""
    assert request.get("action") == ACTION

    team = request.get("team")
    if (
        not isinstance(team, str)
        or not TEAM_NAME_RE.match(team)
        or team.endswith("-packagers")
    ):
        raise ValueError(
            f"'team' must be a lowercase name, only dashes allowed, NOT ending in '-packagers' "
            f"(e.g. 'my-app-plugins'), got {team!r}."
        )

    maintainers = request.get("maintainers")
    if not isinstance(maintainers, list) or not maintainers:
        raise ValueError("'maintainers' must be a non-empty list of GitHub usernames.")
    for maintainer in maintainers:
        if not isinstance(maintainer, str) or not GITHUB_USERNAME_RE.match(maintainer):
            raise ValueError(
                f"Invalid maintainer {maintainer!r}: use plain GitHub usernames, "
                "without '@' and without teams."
            )

    discussion = request.get("discussion")
    if not isinstance(discussion, str) or not discussion.startswith(
        DISCUSSION_URL_PREFIX
    ):
        raise ValueError(
            "'discussion' must link to the issue or PR in the conda-forge organization "
            "where the team was agreed on."
        )


def _exists(url):
    """True for 2xx/3xx, False for 404; anything else is an error, not an answer."""
    r = requests.head(url)
    if r.status_code == 404:
        return False
    if r.status_code < 400:
        return True
    raise RuntimeError(f"Could not check {url}: HTTP {r.status_code}")


def check(request):
    _validate(request)
    team = request["team"] + "-packagers"

    if _exists(f"https://github.com/{GH_ORG}/{team}-feedstock"):
        raise RuntimeError(f"conda-forge/{team}-feedstock already exists.")

    if _exists(
        "https://raw.githubusercontent.com/conda-forge/feedstock-outputs/main/"
        + _get_sharded_path(team)
    ):
        raise RuntimeError(
            f"A package named {team!r} is registered in feedstock-outputs. "
            "Pick another team name."
        )

    missing = []
    for maintainer in request["maintainers"]:
        if not _exists(f"https://github.com/{maintainer}"):
            missing.append(maintainer)
    if missing:
        raise RuntimeError(f"These GitHub users could not be found: {missing}")


def _recipe(team, description, maintainers):
    maintainers_yaml = "\n".join(f"    - {m}" for m in maintainers)
    today = datetime.now(UTC).strftime("%Y.%m.%d")
    return textwrap.dedent("""\
        # This recipe is a placeholder: it never builds anything.
        # It only exists so that `extra.recipe-maintainers` manages the members
        # of the conda-forge/{team} GitHub team. See README.md.
        schema_version: 1

        package:
          name: {team}
          version: "{today}"  # date of creation

        build:
          number: 0
          skip: true  # no package to be built

        about:
          homepage: https://github.com/conda-forge/{team}-feedstock
          summary: "{description}"
          license: BSD-3-Clause
          license_file: ../LICENSE

        extra:
          recipe-maintainers:
        {maintainers_yaml}
        """).format(
        team=team,
        description=description,
        maintainers_yaml=maintainers_yaml,
        today=today,
    )


def _readme(team, description, discussion):
    return textwrap.dedent("""\
        # conda-forge/{team}

        {description}

        This repository is **not a package**. It manages the members of the
        [`@conda-forge/{team}`](https://github.com/orgs/conda-forge/teams/{team})
        GitHub team, which co-maintains the feedstocks that list
        `conda-forge/{team}` in their `extra.recipe-maintainers`.

        Nothing is ever built or uploaded from here: the recipe is skipped on every
        platform, no CI is configured, and no package named `{team}` is published.

        ## Joining or leaving the team

        The members of the team are the `extra.recipe-maintainers` listed in
        [`recipe/recipe.yaml`](recipe/recipe.yaml). To change them:

        - open a pull request editing that list, to be merged by a current member; or
        - ask a current member to comment `@conda-forge-admin, please add user @<username>`
          in an issue of this repository.

        Once the change is on `main`, the conda-forge webservices update the GitHub team.

        ## Using the team in a feedstock

        Add `conda-forge/{team}` to `extra.recipe-maintainers` in the feedstock's recipe.

        ## Background

        - Team creation discussed in: {discussion}
        - Documentation: https://conda-forge.org/docs/maintainer/maintenance_teams/
        """).format(team=team, description=description.strip(), discussion=discussion)


def _configure(feedstock_dir):
    yaml = YAML()
    cfg_path = os.path.join(feedstock_dir, "conda-forge.yml")
    with open(cfg_path) as fp:
        cfg = yaml.load(fp.read()) or {}

    cfg.setdefault("github", {})
    cfg["github"]["branch_name"] = "main"
    cfg["github"]["tooling_branch_name"] = "main"
    cfg.setdefault("bot", {})
    cfg["bot"].setdefault("version_updates", {})
    cfg["bot"]["version_updates"]["skip"] = True
    cfg["bot"]["automerge"] = False
    cfg["skip_render"] = ["README.md"]
    # Nothing is built, but if that ever changes, uploads must still be validated.
    cfg["conda_forge_output_validation"] = True
    for provider in ("azure", "github_actions"):
        cfg.setdefault(provider, {})
        cfg[provider]["upload_packages"] = False

    with open(cfg_path, "w") as fp:
        yaml.dump(cfg, fp)


def _run(cmd, cwd=None, redact=None):
    printable = " ".join(cmd)
    if redact:
        printable = printable.replace(redact, "***")
    print("Running:", printable, flush=True)
    subprocess.check_call(cmd, cwd=cwd)


def _create_feedstock(request):
    team = request["team"] + "-packagers"
    maintainers = request["maintainers"]
    discussion = request["discussion"]
    description = f"A multi-feedstock maintenance team for {request['team']}"
    repo_name = f"{team}-feedstock"
    token = os.environ["GITHUB_ADMIN_TOKEN"]

    write_secrets_to_files(github_token_key="GITHUB_ADMIN_TOKEN")
    gh = github.Github(auth=github.Auth.Token(token))

    with tempfile.TemporaryDirectory() as tmpdir:
        recipe_dir = os.path.join(tmpdir, "recipe")
        os.makedirs(recipe_dir)
        with open(os.path.join(recipe_dir, "recipe.yaml"), "w") as fp:
            fp.write(_recipe(team, description, maintainers))

        feedstock_dir = os.path.join(tmpdir, repo_name)
        _run(
            [
                "conda-smithy",
                "init",
                recipe_dir,
                "--feedstock-directory",
                feedstock_dir,
            ]
        )

        # Creates the repository (or reuses it on a retry) with the usual
        # conda-forge settings. `--add-teams` is NOT used: webservices creates or
        # adopts the team after the push below.
        _run(
            [
                "conda-smithy",
                "register-github",
                feedstock_dir,
                "--organization",
                GH_ORG,
            ]
        )
        gh_repo = gh.get_repo(f"{GH_ORG}/{repo_name}")
        gh_repo.edit(
            description=(
                f"Not a package: manages the members of the conda-forge/{team} team."
            ),
            homepage=f"https://github.com/orgs/{GH_ORG}/teams/{team}",
        )

        # On purpose, none of the steps from create_feedstocks.py that enable uploads:
        # no `register-ci`, no `generate-feedstock-token`/`register-feedstock-token`,
        # no `rotate-binstar-token`, and no output registration in feedstock-outputs.

        _configure(feedstock_dir)
        with open(os.path.join(feedstock_dir, "README.md"), "w") as fp:
            fp.write(_readme(team, description, discussion))
        # An empty ID registry lets webservices manage the team members.
        with open(os.path.join(feedstock_dir, ".recipe_maintainers.json"), "w") as fp:
            fp.write("{}")
        _run(
            [
                "git",
                "add",
                "-f",
                "conda-forge.yml",
                "README.md",
                ".recipe_maintainers.json",
            ],
            cwd=feedstock_dir,
        )
        _run(["conda-smithy", "rerender", "--no-check-uptodate"], cwd=feedstock_dir)

        # Never use "[cf admin skip]" here: the push must trigger the team update.
        _run(
            [
                "git",
                "commit",
                "--allow-empty",
                "-am",
                f"Set up the placeholder feedstock for the conda-forge/{team} team",
            ],
            cwd=feedstock_dir,
        )
        remote = f"https://x-access-token:{token}@github.com/{GH_ORG}/{repo_name}.git"
        _run(["git", "push", remote, "HEAD:main"], cwd=feedstock_dir, redact=token)

    print(
        f"Created conda-forge/{repo_name} for the conda-forge/{team} team.", flush=True
    )


def run(request: dict[str, object]) -> dict[str, object] | None:
    # Only the static checks: on a retry, the repository may exist already.
    _validate(request)
    try:
        _create_feedstock(request)
    except Exception as e:  # noqa
        print(
            f"failed to create the feedstock for {request['team']!r}: {e!r}", flush=True
        )
        return request
    return None
