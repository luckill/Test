import socket
import subprocess
import sys

import pytest

from taskbot import sandbox as sandbox_module
from taskbot.sandbox import MAX_OUTPUT, SANDBOX_EXEC, Sandbox, SandboxError


def _available():
    # A sandbox cannot be started inside another one, which is where taskbot runs a repo's tests.
    if sys.platform != "darwin":
        return False
    return subprocess.run([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"]).returncode == 0


needs_sandbox = pytest.mark.skipif(not _available(), reason="the macOS sandbox cannot be started here")


@pytest.fixture
def box(tmp_path):
    for name in ("repo", "home", "tmp", "git"):
        (tmp_path / name).mkdir()
    return Sandbox(tmp_path / "repo", tmp_path / "home", tmp_path / "tmp", read_only=(tmp_path / "git",))


@needs_sandbox
def test_commands_write_to_their_own_folders_only(box, tmp_path):
    assert box.run("echo hi > a && echo hi > $HOME/b && echo hi > $TMPDIR/c && cat a", 10).output == "hi\n"
    for path in (tmp_path / "outside", tmp_path / "git" / "config"):
        assert not box.run(f"touch '{path}'", 10).ok
        assert not path.exists()


@needs_sandbox
def test_the_folder_itself_can_be_made_read_only(box):
    (box.folder / "a").write_text("hi")
    reader = Sandbox(box.folder, box.home, box.temp, read_only=(box.folder,))
    assert reader.run("cat a && touch $TMPDIR/b", 10).output == "hi"
    assert not reader.run("echo changed > a", 10).ok and (box.folder / "a").read_text() == "hi"


@needs_sandbox
def test_other_files_cannot_be_read(box, tmp_path):
    (tmp_path / "secret").write_text("hunter2")
    (box.folder / "link").symlink_to(tmp_path / "secret")
    for path in (tmp_path / "secret", "link"):
        result = box.run(f"cat '{path}'", 10)
        assert not result.ok and "hunter2" not in result.output


@needs_sandbox
def test_the_services_environment_is_not_passed_on(box, monkeypatch):
    monkeypatch.setenv("JIRA_API_TOKEN", "hunter2")
    assert "hunter2" not in box.run("env", 10).output


@needs_sandbox
def test_servers_on_this_computer_are_out_of_reach_unless_allowed(box):
    with socket.create_server(("127.0.0.1", 0)) as server:
        connect = f"exec 3<>/dev/tcp/127.0.0.1/{server.getsockname()[1]}"
        assert not box.run(connect, 10).ok
        assert Sandbox(box.folder, box.home, box.temp, localhost=True).run(connect, 10).ok


@needs_sandbox
def test_a_command_that_takes_too_long_is_stopped(box):
    result = box.run("echo started; sleep 60", 1)
    assert (result.exit_code, result.ok, result.output) == (None, False, "started\n")


@needs_sandbox
def test_the_end_of_long_output_is_kept(box):
    output = box.run(f"head -c {MAX_OUTPUT} /dev/zero | tr '\\0' x; echo; echo FAILED", 10).output
    assert output.startswith("[") and output.endswith("FAILED\n") and len(output) < MAX_OUTPUT + 100


def test_nothing_runs_without_a_sandbox(box, monkeypatch):
    monkeypatch.setattr(sandbox_module, "SANDBOX_EXEC", "/nonexistent")
    with pytest.raises(SandboxError):
        box.run("touch ran", 10)
    assert not (box.folder / "ran").exists()
