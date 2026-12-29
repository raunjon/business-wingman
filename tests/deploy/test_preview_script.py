"""deploy/preview.sh: a new preview's data starts as a copy of staging's.

Runs the real script with --dry-run (it prints the docker commands instead of running them)
and a stand-in `docker` that knows which volumes exist.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "preview.sh"

FAKE_DOCKER = """#!/usr/bin/env bash
# Only what preview.sh asks outside `run`: which volumes and containers exist.
if [ "$1 $2" = "volume inspect" ]; then
  [ -e "$FAKE_STATE/volume-$3" ]
  exit $?
fi
exit 0
"""

# Where previews are served and routed: from the environment or the server's .env, never hard-coded.
ROUTING = (
    "PREVIEW_DOMAIN=example.test\n"
    "PREVIEW_NETWORK=staging_default\n"
    "PREVIEW_TRAEFIK_CONTAINER=staging-traefik-1\n"
)
ENV = "DRAFTER=fake\n" + ROUTING

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture
def server(tmp_path):
    """The server folder: the script, its .env, a checkout to build, and existing volumes."""
    folder = tmp_path / "wingman"
    folder.mkdir()
    shutil.copy(SCRIPT, folder / "preview.sh")
    (folder / ".env").write_text(ENV)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "Dockerfile").write_text("FROM scratch\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER)
    (bin_dir / "docker").chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()

    def run(*args, volumes=(), env=None, ok=True):
        for volume in volumes:
            (state / f"volume-{volume}").touch()
        result = subprocess.run(
            ["bash", str(folder / "preview.sh"), "--dry-run", *args],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_STATE": str(state),
                **(env or {}),
            },
        )
        assert (result.returncode == 0) == ok, result.stdout + result.stderr
        return result.stdout + result.stderr

    run.folder = folder
    run.checkout = str(checkout)
    return run


COPY = (
    "docker run --rm --network none -v wingman-wingman-data:/from -v wingman-bw-7-data:/data"
    " wingman/app:bw-7 wingman copy-db /from/wingman.db /data/wingman.db"
)


def test_a_new_preview_starts_from_a_copy_of_staging(server):
    out = server("up", "BW-7-thing", server.checkout, volumes=["wingman-wingman-data"])

    assert COPY in out
    # The copy is made before the preview starts on that volume.
    assert out.index(COPY) < out.index("docker run -d --name wingman-bw-7")


def test_a_redeploy_keeps_the_previews_own_data(server):
    out = server(
        "up",
        "BW-7-thing",
        server.checkout,
        volumes=["wingman-wingman-data", "wingman-bw-7-data"],
    )

    assert "copy-db" not in out


def test_can_be_turned_off_in_the_env_file(server):
    (server.folder / ".env").write_text(ENV + "PREVIEW_COPY_STAGING_DATA=no\n")

    out = server("up", "BW-7-thing", server.checkout, volumes=["wingman-wingman-data"])

    assert "copy-db" not in out


def test_can_be_turned_off_in_the_environment(server):
    out = server(
        "up",
        "BW-7-thing",
        server.checkout,
        volumes=["wingman-wingman-data"],
        env={"PREVIEW_COPY_STAGING_DATA": "no"},
    )

    assert "copy-db" not in out


def test_staging_itself_never_copies(server):
    out = server("staging", server.checkout)

    assert "copy-db" not in out


def test_staging_checks_its_knowledge_read_only_and_runs_with_it_writable(server):
    """The dashboard's editor saves into staging's knowledge folder (BW-58/59)."""
    knowledge = server.folder / "knowledge"
    knowledge.mkdir()

    out = server("staging", server.checkout)

    lines = out.splitlines()
    check = next(line for line in lines if "wingman check" in line)
    start = next(line for line in lines if "docker run -d --name wingman-wingman" in line)
    assert f"-v {knowledge}:/app/knowledge:ro" in check
    assert f"-v {knowledge}:/app/knowledge " in start
    assert ":ro" not in start


def test_routing_comes_from_the_env_file(server):
    out = server("up", "BW-7-thing", server.checkout)

    assert "--network staging_default" in out
    assert "PUBLIC_BASE_URL=https://bw-7.example.test" in out
    assert "Host(`bw-7.example.test`)" in out


def test_the_environment_wins_over_the_env_file(server):
    out = server(
        "up",
        "BW-7-thing",
        server.checkout,
        env={"PREVIEW_DOMAIN": "previews.test", "PREVIEW_NETWORK": "other_net"},
    )

    assert "--network other_net" in out
    assert "PUBLIC_BASE_URL=https://bw-7.previews.test" in out


def test_an_empty_environment_value_falls_back_to_the_env_file(server):
    """A workflow passes an unset repository variable as an empty string."""
    out = server("up", "BW-7-thing", server.checkout, env={"PREVIEW_DOMAIN": ""})

    assert "PUBLIC_BASE_URL=https://bw-7.example.test" in out


@pytest.mark.parametrize(
    "missing", ["PREVIEW_DOMAIN", "PREVIEW_NETWORK", "PREVIEW_TRAEFIK_CONTAINER"]
)
def test_a_deploy_without_routing_settings_stops(server, missing):
    lines = [line for line in ENV.splitlines() if not line.startswith(missing + "=")]
    (server.folder / ".env").write_text("\n".join(lines) + "\n")

    out = server("up", "BW-7-thing", server.checkout, ok=False)

    assert missing in out
    assert "docker run -d" not in out
