"""TmuxSession: sessions, windows and panes; exit status in shell and exec
mode; stopping (stop_pane, stop_all) and the stopped state."""

import json
import os
import signal
import time

import pytest

from helpers import fmt, pane_text, title, wait_until
from libtmux_easy import PANE_MODE_EXEC, PANE_MODE_WRAP, TmuxSession, session_exists
from libtmux_easy import lte_dash
from libtmux_easy.tmuxcmd import tmux


def test_create_and_kill_existing(make_session):
    """create() refuses an existing name unless kill_existing; the first
    new_window() reuses the session's initial window."""
    session = make_session("lte-test-create", window=None)
    assert session.session_name == "lte-test-create"
    assert session_exists("lte-test-create")
    with pytest.raises(ValueError, match="already exists"):
        TmuxSession.create("lte-test-create", kill_existing=False)
    session = make_session("lte-test-create", window=None)
    assert session.new_window("w").name == "w"
    assert len(session.windows) == 1


class TestWindowsAndPanes:

    def test_first_pane_replaces_the_placeholder(self, session, tmp_path):
        """A window's placeholder pane is gone once the first pane is split
        off it: every pane is named, and a capture keeps no file for it."""
        session.capture(None, str(tmp_path))
        session.new_pane("a", "sleep 30")
        session.new_window("w")
        pane = session.new_pane("p", "sleep 30", env={"LTE_X": "1"})
        assert [p.id for p in session.current_window.panes] == [pane.id]
        assert all(session.get_pane_name(p) for w in session.windows for p in w.panes)
        assert sorted(os.listdir(tmp_path)) == ["main.a.log", "w.p.log"]

    def test_names_lookup_and_select(self, session):
        """Names are unique per window, and find panes and windows."""
        p1 = session.new_pane("p1", "true")
        p2 = session.new_pane("p2", "true")
        with pytest.raises(ValueError, match="already exists"):
            session.new_pane("p1", "true")
        with pytest.raises(ValueError, match="already exists"):
            session.new_window("main")
        session.new_window("other")
        assert session.get_pane_name(session.new_pane("p1", "true")) == "other:p1"

        assert session.get_pane("main:p1").id == p1.id
        assert session.get_pane(p2.id).id == p2.id
        assert session.select_pane("main:p1").id == p1.id
        assert session.select_window("other").name == "other"

    def test_send_keys_and_command_before(self, session):
        session.send_command_before("export LTE_X=from_before")
        pane = session.new_pane("p", "echo before=$LTE_X")
        session.send_keys("echo sent_$((6*7))", target_pane="main:p")

        assert wait_until(lambda: "sent_42" in pane_text(pane))
        assert "before=from_before" in pane_text(pane)
        assert session.commands["main:p"] == ["echo before=$LTE_X", "echo sent_$((6*7))"]

    def test_default_mode(self, make_session):
        session = make_session(mode=PANE_MODE_EXEC)
        exec_pane = session.new_pane("a", "sleep 30")
        assert session.set_default_mode(PANE_MODE_WRAP) == PANE_MODE_EXEC
        wrap_pane = session.new_pane("b", "sleep 30")
        shell_pane = session.new_pane("c", "sleep 30", mode="shell")  # explicit wins

        assert session.pane_modes[exec_pane.id] == PANE_MODE_EXEC
        assert session.pane_modes[wrap_pane.id] == PANE_MODE_WRAP
        assert session.pane_modes[shell_pane.id] == "shell"
        with pytest.raises(ValueError, match="mode must be one of"):
            session.set_default_mode("bogus")
        with pytest.raises(ValueError, match="mode must be one of"):
            TmuxSession.create("lte-test-bad-mode", mode="bogus")

    def test_env_levels(self, make_session):
        """Session, window and pane env merge, later levels winning; the
        window's reused first pane gets it too; SKIP_ENV never goes in."""
        session = make_session(
            window=None,
            env={"LTE_A": "session", "LTE_B": "session", "TERM": "bogus", "TMUX_PANE": "%bogus"},
        )
        session.new_window("w", env={"LTE_B": "window", "LTE_C": "window"})
        show = "echo a=$LTE_A,b=$LTE_B,c=$LTE_C,term=$TERM,pane=$TMUX_PANE"
        first = session.new_pane("first", show)
        second = session.new_pane("second", show, env={"LTE_C": "pane"})

        assert wait_until(lambda: "a=session,b=window,c=window," in pane_text(first))
        assert wait_until(lambda: "a=session,b=window,c=pane," in pane_text(second))
        for pane in (first, second):
            assert "term=bogus" not in pane_text(pane)
            assert f"pane={pane.id}" in pane_text(pane)

    def test_big_environment(self, session):
        """An environment past tmux's 16 KB command limit (a sourced ROS
        workspace's is ~11 KB, plus a window's and a pane's) still reaches
        every pane: 'command too long' before."""
        big = {f"LTE_BIG_{i}": "x" * 1000 for i in range(20)}
        first = session.new_pane("first", "echo n=${#LTE_BIG_0},${#LTE_BIG_19}", env=big)
        second = session.new_pane("second", "echo n=${#LTE_BIG_0},${#LTE_BIG_19}", env=big)
        for pane in (first, second):
            assert wait_until(lambda: "n=1000,1000" in pane_text(pane))

    @pytest.mark.parametrize("mode", ["shell", PANE_MODE_EXEC, PANE_MODE_WRAP])
    def test_exact_environment(self, make_session, tmp_path, monkeypatch, mode):
        """A pane's environment is exactly ours: nothing from the tmux
        server's, None removes, PATH is ours, odd values survive, and the rc
        file's exports are undone (its alias kept). The session's tmux
        environment is as it was."""
        monkeypatch.setenv("LTE_DROP", "x")
        rc = tmp_path / "rc"
        rc.write_text(
            "export PATH=/rc/bin:$PATH LTE_RC=rc LTE_P=clobbered\n"
            "unset LTE_W\nalias lte_alias='echo alias_ok'\n"
        )
        session = make_session(env={"LTE_DROP": None}, rc=str(rc))
        tmux("set-environment", "-g", "LTE_SERVER", "leak")
        try:
            path = f"/lte/bin:{os.environ['PATH']}"
            session.new_window("w", env={"LTE_W": "w;", "PATH": path})
            odd = 'it\'s "q" $HOME #{pane_id} %if\nline2\\'
            out = tmp_path / "env.json"
            dump = (
                f"python3 -c 'import json,os; json.dump(dict(os.environ), " f'open("{out}", "w"))\''
            )
            pane = session.new_pane(
                "p",
                dump + ("; sleep 30" if mode == PANE_MODE_EXEC else ""),
                mode=mode,
                env={"LTE_P": odd},
            )
            assert wait_until(lambda: out.exists() and out.stat().st_size)
            got = json.loads(out.read_text())
            want = session._pane_environment(session.current_window.id, {"LTE_P": odd})
            ours = {
                "TMUX",
                "TMUX_PANE",
                "TERM",
                "TERM_PROGRAM",
                "TERM_PROGRAM_VERSION",
                "SHELL",
                "PWD",
                "OLDPWD",
                "SHLVL",
                "_",
                "LTE_DIR",
            }
            assert {k: v for k, v in got.items() if k not in ours} == {
                k: v for k, v in want.items() if k not in ours
            }
            assert got["LTE_P"] == odd and got["LTE_W"] == "w;" and got["PATH"] == path
            assert "LTE_SERVER" not in got and "LTE_DROP" not in got and "LTE_RC" not in got
            if mode != PANE_MODE_EXEC:
                session.send_keys("lte_alias", target_pane=pane)
                assert wait_until(lambda: "alias_ok" in pane_text(pane))
            left = tmux("show-environment", "-t", session.id)
            assert not [line for line in left if line.startswith(("LTE_P=", "LTE_W=", "-LTE"))]
        finally:
            tmux("set-environment", "-gu", "LTE_SERVER")

    def test_shell_edits_survive_rerun(self, session, tmp_path):
        """The env is put back once, at shell start: an export typed in the
        pane reaches the next run."""
        out = tmp_path / "v"
        pane = session.new_pane(
            "p", "echo ${LTE_E:-unset} > " + str(out) + "; true", mode=PANE_MODE_WRAP
        )  # an operator: run as bash -c, so the rerun expands it again
        assert wait_until(lambda: out.exists() and out.read_text() == "unset\n")
        session.send_keys("export LTE_E=edited", target_pane=pane)
        session.wait_for_pane_idle(pane, timeout=10)
        session.respawn_pane(pane)
        assert wait_until(lambda: out.read_text() == "edited\n")

    def test_copy_environment(self, session):
        """Panes started afterwards get it, with no sourcing step; a hand-made
        pane too, as it is the session's tmux environment."""
        session.copy_environment({"LTE_COPIED": "hello"})
        pane = session.new_pane("p", "echo got=$LTE_COPIED")
        assert wait_until(lambda: "got=hello" in pane_text(pane))
        out = session.server.cmd("show-environment", "-t", session.id, "LTE_COPIED").stdout
        assert out == ["LTE_COPIED=hello"]

    def test_exec_respawn_keeps_env(self, session, tmp_path):
        out = tmp_path / "v"
        pane = session.new_pane(
            "p", f"sh -c 'echo $LTE_V > {out}'", mode=PANE_MODE_EXEC, env={"LTE_V": "kept"}
        )
        assert wait_until(lambda: out.exists() and out.read_text() == "kept\n")
        out.unlink()
        session.respawn_pane(pane)
        assert wait_until(lambda: out.exists() and out.read_text() == "kept\n")

    def test_layouts(self, make_session):
        session = make_session(window=None)
        # The first window must keep its layout too, or splits are never
        # re-tiled and the 6th fails with 'no space for new pane'.
        session.new_window("many", layout="main-horizontal")
        for i in range(4):
            session.new_pane(f"p{i}", "sleep 30", target_pid_timeout=0.1)
        session.new_window("other")
        # Back by name: a new Window object, as testing's tmux backend does.
        session.current_window = session.resolve_target_window("many")
        for i in range(4, 8):
            session.new_pane(f"p{i}", "sleep 30", target_pid_timeout=0.1)
        assert len(session.get_window("many").panes) == 8

    def test_failed_split_clears_the_pipe_request(self, session, tmp_path):
        """The one-shot '@lte_pipe_next*' request is cleared by the split's
        own tmux script: also when the split fails, or the next pane made
        would be piped to the failed one's file."""
        session.new_window("w", layout=None)  # 'tiled' would make room
        a = session.new_pane("a", "sleep 30")
        session.new_pane("tiny", "sleep 30", size=1)  # no room to split it
        failed = tmp_path / "failed.log"
        with pytest.raises(Exception, match="no space for new pane"):
            session.new_pane("x", "echo x; sleep 30", target="w:tiny", pane_capture=str(failed))
        for opt in ("@lte_pipe_next", "@lte_pipe_next_cmd", "@lte_pipe_next_from"):
            assert tmux("show-options", "-qv", "-t", session.id, opt) == []
        own = tmp_path / "own.log"
        session.new_pane("b", "echo own-b; sleep 30", target=a, pane_capture=str(own))
        c = session.new_pane("c", "echo plain-c; sleep 30", target=a)
        hand = session.server.cmd(
            "split-window", "-d", "-t", a.id, "-P", "-F", "#{pane_id}", "echo hand; sleep 30"
        ).stdout[0]
        assert wait_until(lambda: own.exists() and "own-b" in own.read_text())
        assert wait_until(lambda: "plain-c" in pane_text(c))
        assert wait_until(lambda: "hand" in pane_text(session.get_pane(hand)))
        assert not failed.exists() or not failed.read_text()
        assert "plain-c" not in own.read_text() and "hand" not in own.read_text()
        assert [fmt(session, p, "#{pane_pipe}") for p in (c.id, hand)] == ["0", "0"]

    def test_title_shows_status(self, session):
        """Titles look like 'p [running]'. A shell-split tmux command string
        used to drop everything after the space."""
        pane = session.new_pane("p", "sh -c 'sleep 0.3; exit 3'")
        assert title(pane) == "p [running]"
        assert wait_until(lambda: title(pane) == "p [exited 3]")

    def test_text_with_dash_t_goes_to_its_pane(self, session):
        """libtmux's Pane.cmd() drops its own '-t <pane>' when any argument
        merely contains '-t' (e.g. '--topic'), so the keys went to the active
        pane. Here the first pane is the active one."""
        first = session.new_pane("first", "true")
        second = session.new_pane("second", "echo tag-$((6*7)) --topic x")
        session.set_pane_title(second, "my-topic")

        assert wait_until(lambda: "tag-42" in pane_text(second))
        assert "tag-42" not in pane_text(first)
        assert title(second).startswith("my-topic")
        assert not title(first).startswith("my-topic")


class TestShellMode:
    def test_exit_code(self, session):
        pane = session.new_pane("x", "sh -c 'sleep 0.5; exit 42'")
        assert session.is_running(pane)
        assert session.exit_status(pane).known is False

        session.wait_for_pane_idle(pane, timeout=5.0)
        status = session.exit_status(pane)
        assert (status.code, status.signal, status.ok) == (42, None, False)
        assert session.exit_status(pane) == status  # cached: a re-probe would read 0

    def test_sigint_handler_exit_code(self, session):
        cmd = (
            "python3 -c 'import signal, sys, time; "
            "signal.signal(signal.SIGINT, lambda *a: sys.exit(7)); time.sleep(300)'"
        )
        pane = session.new_pane("x", cmd)
        time.sleep(0.5)  # until the handler is installed
        session.stop_pane(pane, sigint_timeout=5.0)
        assert session.exit_status(pane).code == 7

    def test_slow_shell_start(self, session, tmp_path):
        """The pane's shell still runs ~/.bashrc when new_pane() is called:
        the command is tracked, not the rc file's 'sleep'. Ctrl-C shows up as
        $? = 130: signal 2, but only inferred."""
        (tmp_path / ".bashrc").write_text("sleep 1\nPS1='slow$ '\n")
        pane = session.new_pane("x", "sleep 100", env={"HOME": str(tmp_path)})
        time.sleep(0.5)
        assert session.is_running(pane)
        assert session.stop_pane(pane, sigint_timeout=5.0)
        status = session.exit_status(pane)
        assert (status.signal, status.inferred) == (2, True)


def _exec_status(session, pane):
    """exit_status() of an exec pane; xfail if tmux lost it. tmux sometimes
    never records an exec pane's status (docs/KNOWN_ISSUES.md), more often
    under pytest for a command that sleeps, then exits."""
    status = session.exit_status(pane)
    if status.code is None and status.signal is None:
        pytest.xfail("tmux lost the status (docs/KNOWN_ISSUES.md)")
    return status


class TestExecMode:

    def test_exit_code_from_tmux(self, session):
        """Also: the window's initial pane runs the command, not a shell."""
        pane = session.new_pane("x", "sh -c 'sleep 0.5; exit 42'", mode=PANE_MODE_EXEC)
        session.wait_for_pane_idle(pane, timeout=5.0)

        assert session._pane_fmt(pane, "#{pane_dead}") == "1"  # pane kept
        status = _exec_status(session, pane)
        assert status.code == 42
        assert status.inferred is False

    @pytest.mark.xfail(
        reason="tmux often never records a SIGINT'd exec pane's status " "(docs/KNOWN_ISSUES.md)",
        strict=False,
    )
    def test_signal_distinguished_from_code(self, session):
        pane = session.new_pane("x", "sh -c 'exec sleep 300'", mode=PANE_MODE_EXEC)
        assert session.is_running(pane)
        assert session.stop_pane(pane, sigint_timeout=5.0)
        status = session.exit_status(pane)
        assert (status.signal, status.code, status.inferred) == (2, None, False)

    def test_command_before_and_respawn(self, session):
        """The status is the command's, not the setup shell's."""
        session.send_command_before("true")
        pane = session.new_pane("x", "sh -c 'exit 5'", mode=PANE_MODE_EXEC)
        session.wait_for_pane_idle(pane, timeout=5.0)
        assert _exec_status(session, pane).code == 5

        session.respawn_pane(pane, "sh -c 'exit 22'")
        session.wait_for_pane_idle(pane, timeout=5.0)
        assert _exec_status(session, pane).code == 22


@pytest.mark.parametrize(
    "mode, wait_start",
    [
        ("shell", True),
        ("exec", True),
        ("wrap", True),
        ("wrap", False),
    ],
)
def test_command_before_failed(make_session, tmp_path, mode, wait_start):
    """A failed setup: the command doesn't run, and the pane exits with the
    setup's status. One that works: the command runs after it."""
    session = make_session(mode=mode, wait_start=wait_start)
    session.send_command_before("cd /nonexistent-lte-dir")
    calls = []
    pane = session.new_pane("x", "touch ran", on_exit=calls.append)
    session.wait_for_exit(pane, timeout=10)
    status = _exec_status(session, pane) if mode == PANE_MODE_EXEC else session.exit_status(pane)
    assert status.code == 1
    assert wait_until(lambda: calls) and calls[0].exit_status.code == 1

    session.send_command_before(f"cd {tmp_path}")
    pane = session.new_pane("y", "sh -c 'touch ran; exit 3'")
    session.wait_for_exit(pane, timeout=10)
    status = _exec_status(session, pane) if mode == PANE_MODE_EXEC else session.exit_status(pane)
    assert status.code == 3
    assert os.listdir(tmp_path) == ["ran"]  # only the second pane's


@pytest.mark.parametrize(
    "mode, cmd",
    [
        ("shell", "sh -c 'sleep 0.3; exit 7'"),
        ("shell", "sh -c 'exit 7'"),  # gone before its pid is seen
        ("exec", "sh -c 'sleep 0.3; exit 7'"),
    ],
)
def test_wait_for_exit_after_it_ended(session, mode, cmd):
    """Watched only after the command ended: the callback still fires, and
    wait_for_exit() returns the status, not unknown at the timeout."""
    pane = session.new_pane("x", cmd, mode=mode)
    assert wait_until(lambda: not session.is_running(pane))
    time.sleep(0.5)
    calls = []
    session.watch_pane(pane, calls.append)
    assert wait_until(lambda: calls, timeout=5) and len(calls) == 1
    status = session.wait_for_exit(pane, timeout=5)
    if mode == PANE_MODE_EXEC:
        status = _exec_status(session, pane)
    assert status.code == 7


@pytest.mark.parametrize("mode", ["shell", PANE_MODE_WRAP])
def test_wait_for_exit_leaves_no_callback(session, mode):
    """Each wait unregisters its callback, timed out or not: a pane polled
    in a loop doesn't collect one per call. Its own on_exit stays and fires
    once; a wait after the exit returns at once."""
    calls = []
    pane = session.new_pane("x", "sh -c 'sleep 1; exit 3'", mode=mode, on_exit=calls.append)
    for _ in range(3):
        assert not session.wait_for_exit(pane, timeout=0.05).known
    assert session.wait_for_exit(pane, timeout=5).code == 3
    start = time.time()
    for _ in range(2):
        assert session.wait_for_exit(pane, timeout=5).code == 3
    assert time.time() - start < 0.5
    assert session._exit_callbacks[pane.id] == [calls.append]
    assert len(calls) == 1


def test_shell_loop_runs_until_the_loop_ends(session):
    """A loop the shell runs itself: each child exiting isn't the end, and
    nothing is typed into it. The loop's own status is the exit status."""
    calls = []
    pane = session.new_pane(
        "loop", "for i in 1 2 3; do sleep 0.5; done; false", on_exit=calls.append
    )
    time.sleep(0.8)  # the first sleep is gone
    assert session.is_running(pane) and not calls
    assert wait_until(lambda: calls, timeout=10) and len(calls) == 1
    assert session.exit_status(pane).code == 1
    assert pane_text(pane).count("echo __LTE_EXIT__") == 1  # probed once, at the end


def _input_line(pane):
    return [line.rstrip() for line in pane_text(pane).splitlines() if line.strip()][-1]


def test_shell_enter_false_is_not_probed(session):
    """Shell mode, typed without Enter: the '$?' probe's Enter would submit
    the half-typed line. Not probed, not ended, until send_keys() submits it.
    Then the same at the prompt, after a run ended."""
    calls = []
    cmd = "echo held_$((6*7)); sh -c 'exit 3'"
    pane = session.new_pane("x", cmd, enter=False, on_exit=calls.append)
    time.sleep(1.5)  # past the watcher's settle and a probe's wait
    assert session.exit_status(pane).known is False
    assert not calls and not session.is_running(pane)
    assert _input_line(pane).endswith(cmd)
    assert "held_42" not in pane_text(pane) and "__LTE_EXIT__" not in pane_text(pane)

    session.send_keys("", target_pane=pane)
    assert session.wait_for_exit(pane, timeout=5).code == 3
    assert wait_until(lambda: calls) and "held_42" in pane_text(pane)

    cmd = "sh -c 'exit 5'"
    session.send_keys(cmd, enter=False, target_pane=pane)
    time.sleep(1.0)
    assert _input_line(pane).endswith(cmd)
    assert session.exit_status(pane).code == 3  # the last run's, read first
    session.send_keys("", target_pane=pane)
    assert wait_until(lambda: session.exit_status(pane).code == 5)
    assert len(calls) == 2


def test_exec_pane_exiting_at_once_in_a_split(session):
    """A split's command starts with the pane: remain-on-exit has to be on
    already, or the pane (and its status) is gone."""
    session.new_pane("first", "sleep 30")
    pane = session.new_pane("fast", "sh -c 'exit 3'", mode=PANE_MODE_EXEC)
    assert _exec_status_wait(session, pane).code == 3
    # The window's own option (the format would read the active pane's).
    assert tmux("show-options", "-wqv", "-t", f"{session.id}:main", "remain-on-exit") in (
        [],
        ["off"],
    )


def _exec_status_wait(session, pane):
    session.wait_for_exit(pane, timeout=5)
    return _exec_status(session, pane)


class TestStopping:
    def test_stop_pane(self, session):
        """SIGINT, then SIGTERM for one that ignores it; an idle pane is
        stopped already."""
        sleeper = session.new_pane("sleeper", "sleep 100")
        idle = session.new_pane("idle", "true")
        trapper = session.new_pane("trapper", "trap '' INT; sleep 100")

        assert session.wait_for_pane_idle(sleeper, timeout=0.5, poll_interval=0.1) is False
        assert session.stop_pane(sleeper, sigint_timeout=5.0) is True
        assert session.pane_status(sleeper).stopped == "SIGINT"
        assert session.stop_pane(idle, sigint_timeout=5.0) is True
        assert session.stop_pane(trapper, sigint_timeout=1.0) is True
        assert session.pane_status(trapper).stopped == "SIGTERM"

    def test_stop_all_in_parallel(self, session):
        """One pane ignores SIGINT and needs SIGTERM; in parallel, the whole
        thing takes about one escalation."""
        quick = [session.new_pane(f"q{i}", "sleep 60", mode=PANE_MODE_WRAP) for i in range(3)]
        stubborn = session.new_pane(
            "stubborn", "sh -c 'trap \"\" INT; exec sleep 60'", mode=PANE_MODE_WRAP
        )
        done = session.new_pane("done", "true", mode=PANE_MODE_WRAP)
        session.wait_for_exit(done, timeout=5.0)

        start = time.time()
        results = session.stop_all(sigint_timeout=1.0)

        assert time.time() - start < 3.0
        assert results == {
            "main:q0": True,
            "main:q1": True,
            "main:q2": True,
            "main:stubborn": True,
        }  # 'done' was not running
        assert {session.pane_status(p).stopped for p in quick} == {"SIGINT"}
        assert all(session.exit_status(p).signal == 2 for p in quick)
        assert session.exit_status(stubborn).signal == 15
        assert session.pane_status(stubborn).state == "stopped"
        assert session.pane_status(done).state == "ok"

    @pytest.mark.parametrize("mode", [PANE_MODE_WRAP, "shell", PANE_MODE_EXEC])
    def test_stop_all_takes_one_exit_time(self, session, mode):
        """Many panes, each needing ~1.5 s to exit after SIGINT: the whole
        stop takes about that, not that times the panes."""
        cmd = "bash -c 'trap \"sleep 1.5; exit 0\" INT; while true; do sleep 0.2; done'"
        kwargs = {} if mode == "shell" else {"mode": mode}
        panes = [session.new_pane(f"p{i}", cmd, **kwargs) for i in range(12)]
        time.sleep(0.5)

        start = time.monotonic()
        results = session.stop_all()
        took = time.monotonic() - start

        assert took >= 1.4
        assert took < 6.0  # serial would be 18 s
        assert results == {f"main:p{i}": True for i in range(12)}
        assert {session.pane_status(p).stopped for p in panes} == {"SIGINT"}
        assert not any(session.is_running(p) for p in panes)

    def test_stop_all_escalates_together(self, session):
        """Panes ignoring SIGINT, and one ignoring SIGTERM too, escalate on
        shared deadlines: SIGTERM for all survivors at once, then SIGKILL."""
        no_int = "bash -c 'trap \"\" INT; while true; do sleep 0.2; done'"
        no_term = "bash -c 'trap \"\" INT TERM; while true; do sleep 0.2; done'"
        quick = session.new_pane("quick", "sleep 60", mode=PANE_MODE_WRAP)
        termed = [session.new_pane(f"t{i}", no_int, mode=PANE_MODE_WRAP) for i in range(4)]
        killed = [session.new_pane(f"k{i}", no_term, mode=PANE_MODE_WRAP) for i in range(4)]
        time.sleep(0.5)

        start = time.monotonic()
        results = session.stop_all(sigint_timeout=1.0, sigterm_timeout=1.0, sigkill_timeout=3.0)
        took = time.monotonic() - start

        assert 2.0 <= took < 8.0  # serial: 4 * 1 s + 4 * 2 s
        assert all(results.values()) and len(results) == 9
        assert session.pane_status(quick).stopped == "SIGINT"
        assert {session.pane_status(p).stopped for p in termed} == {"SIGTERM"}
        assert {session.pane_status(p).stopped for p in killed} == {"SIGKILL"}
        assert all(session.exit_status(p).signal == 9 for p in killed)

    def test_idle_shells_are_hung_up(self, session):
        """An interactive shell at its prompt ignores SIGINT and SIGTERM: it
        gets SIGHUP at once. A shell running a command, and 'bash -c', still
        escalate."""
        idle = session.new_pane("idle", "bash", mode=PANE_MODE_WRAP)
        typed = session.new_pane("typed", "bash")  # shell mode: a bash in the pane's shell
        busy = session.new_pane("busy", "bash", mode=PANE_MODE_WRAP)
        session.send_keys("sleep 60", target_pane=busy)
        script = session.new_pane(
            "script", "bash -c 'trap \"\" INT; sleep 60'", mode=PANE_MODE_WRAP
        )
        time.sleep(1.0)

        start = time.monotonic()
        assert session.stop_pane(idle, sigint_timeout=5.0, sigterm_timeout=5.0) is True
        assert time.monotonic() - start < 2.0
        assert session.pane_status(idle).stopped == "SIGHUP"
        assert session.exit_status(idle).signal == signal.SIGHUP

        results = session.stop_all(sigint_timeout=1.0, sigterm_timeout=1.0, sigkill_timeout=3.0)
        assert results == {"main:typed": True, "main:busy": True, "main:script": True}
        assert session.pane_status(typed).stopped == "SIGHUP"
        assert session.pane_status(busy).stopped in ("SIGTERM", "SIGKILL")
        assert session.pane_status(script).stopped == "SIGTERM"

    def test_stop_all_nothing_running(self, session):
        """Panes already ended are left alone; no panes is an empty result."""
        assert session.stop_all() == {}
        done = session.new_pane("done", "true", mode=PANE_MODE_WRAP)
        session.wait_for_exit(done, timeout=5.0)
        assert session.stop_all() == {}
        assert session.pane_status(done).stopped is None

    def test_stop_all_honours_stop_kwargs(self, session):
        """Short timeouts and a fast poll cut a stubborn pane's stop short."""
        stubborn = "bash -c 'trap \"\" INT TERM; while true; do sleep 0.2; done'"
        session.new_pane("s", stubborn, mode=PANE_MODE_WRAP)
        time.sleep(0.5)
        start = time.monotonic()
        results = session.stop_all(
            sigint_timeout=0.3, sigterm_timeout=0.3, sigkill_timeout=3.0, poll_interval=0.05
        )
        assert time.monotonic() - start < 3.0
        assert results == {"main:s": True}  # SIGKILL cannot be trapped

    def test_stop_all_waits_for_starting_panes(self, session):
        """wait_start=False panes are waited for, then stopped."""
        panes = [
            session.new_pane(f"w{i}", "sleep 60", mode=PANE_MODE_WRAP, wait_start=False)
            for i in range(4)
        ]
        results = session.stop_all(sigint_timeout=3.0)
        assert results == {f"main:w{i}": True for i in range(4)}
        assert not any(session.is_running(p) for p in panes)

    def test_stop_all_survives_a_failing_signal(self, session, monkeypatch):
        """SIGTERM raising for one pane doesn't stop the others; the pane
        stays pending and SIGKILL still ends it."""
        no_int = "bash -c 'trap \"\" INT; while true; do sleep 0.2; done'"
        bad = session.new_pane("bad", no_int, mode=PANE_MODE_WRAP)
        good = [session.new_pane(f"g{i}", no_int, mode=PANE_MODE_WRAP) for i in range(3)]
        time.sleep(0.5)
        real = session._signal_pane_processes

        def flaky(pane, sig):
            if pane.id == bad.id and sig == signal.SIGTERM:
                raise RuntimeError("boom")
            return real(pane, sig)

        monkeypatch.setattr(session, "_signal_pane_processes", flaky)
        results = session.stop_all(sigint_timeout=0.5, sigterm_timeout=1.0, sigkill_timeout=3.0)

        assert results == {f"main:{n}": True for n in ("bad", "g0", "g1", "g2")}
        assert {session.pane_status(p).stopped for p in good} == {"SIGTERM"}
        assert session.pane_status(bad).stopped == "SIGKILL"

    def test_stopped_vs_ended_on_its_own(self, session):
        """Same exit status, only one asked to stop; a rerun clears it."""
        stopped = session.new_pane("s", "sleep 60", mode=PANE_MODE_WRAP)
        crashed = session.new_pane("c", "sh -c 'kill -INT $$'", mode=PANE_MODE_WRAP)
        session.wait_for_exit(crashed, timeout=5.0)
        session.stop_pane(stopped, sigint_timeout=5.0)

        assert session.exit_status(stopped) == session.exit_status(crashed)
        assert session.pane_status(stopped).state == "stopped"
        assert session.pane_status(crashed).state == "failed"
        assert str(session.pane_status(stopped)) == "stopped (SIGINT): killed by signal 2"

        session.respawn_pane(stopped, "sh -c 'sleep 0.3; exit 1'")
        assert session.wait_for_exit(stopped, timeout=5.0).code == 1
        assert session.pane_status(stopped).stopped is None
        assert session.pane_status(stopped).state == "failed"


def test_status_file_and_title(make_session, tmp_path):
    path = str(tmp_path / "status.json")
    session = make_session(status_file=path)
    pane = session.new_pane("x", "sleep 60", mode=PANE_MODE_WRAP)
    assert [(e["name"], e["running"]) for e in lte_dash.read_status(path)] == [("main:x", True)]

    session.stop_pane(pane, sigint_timeout=5.0)

    assert wait_until(lambda: title(pane) == "x [stopped]")
    # The title and the file are updated one after the other: wait for both.
    assert wait_until(lambda: lte_dash.read_status(path)[0]["stopped"] == "SIGINT")


def test_status_after_session_closed(session, caplog):
    """Closed under us (lte-close, tmux kill-session): exit events don't
    raise, and status() reports the last known state."""
    events = []
    done = session.new_pane("done", "sh -c 'exit 3'", mode=PANE_MODE_WRAP)
    session.wait_for_exit(done, timeout=5)
    session.new_pane("busy", "sleep 60", mode=PANE_MODE_WRAP, on_exit=events.append)

    session.server.cmd("kill-session", "-t", session.id)

    assert wait_until(lambda: events)
    by_name = {s.name: s for s in session.status()}
    assert by_name["main:done"].exit_status.code == 3
    assert not by_name["main:busy"].running
    assert "raised" not in caplog.text


@pytest.mark.parametrize("history", [False, True])
def test_history(make_session, tmp_path, history):
    """A pane's commands reach the rc file's HISTFILE only with
    create(history=True)."""
    hist = tmp_path / "hist"
    rc = tmp_path / "rc"
    rc.write_text(f"HISTFILE={hist}\nPROMPT_COMMAND='history -a'\n")
    session = make_session(rc=str(rc), history=history)
    pane = session.new_pane("p", "echo lte_hist_$((6*7))")
    assert wait_until(lambda: "lte_hist_42" in pane_text(pane))
    if history:
        assert wait_until(lambda: hist.exists() and "lte_hist_" in hist.read_text())
    else:
        session.send_keys("true", target_pane=pane)  # one more prompt: history -a again
        time.sleep(0.5)
        assert not hist.exists() or "lte_hist_" not in hist.read_text()
