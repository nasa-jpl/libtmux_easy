"""Process discovery: what runs in a pane, and whether it is alive.

Two kinds of function. The stdlib ones read /proc directly, for lte-run and
lte-close: those start once per pane or key press, and importing psutil and
libtmux would cost them ~4x the startup. The psutil ones (process objects,
for the library) import psutil when called. Keep psutil and libtmux out of
the module level: test_wrapper_import_stays_light checks it.
"""

import os
from typing import TYPE_CHECKING, Dict, List, Optional, Tuple, Union

if TYPE_CHECKING:
    import psutil
    from libtmux.pane import Pane
    from libtmux.session import Session

# A pane running one of these is a shell: what it runs are its descendants.
SHELLS = frozenset(("bash", "sh", "zsh", "fish", "dash", "ksh", "tcsh", "csh"))


# ---------- stdlib: /proc ----------


def proc_stat(pid: Union[int, str]) -> Optional[Tuple[str, int, int]]:
    """A process's state, parent and process group, from /proc.

    :return: (state, ppid, pgrp); None if it is gone
    """
    try:
        with open(f"/proc/{pid}/stat") as f:
            # Field 2 (comm) may contain spaces and parens; split after it.
            fields = f.read().rsplit(")", 1)[1].split()
        return fields[0], int(fields[1]), int(fields[2])
    except (OSError, ValueError, IndexError):
        return None


def proc_table() -> Dict[int, Tuple[str, int, int]]:
    """proc_stat() of every process.

    :return: pid -> proc_stat(pid); {} without /proc
    """
    try:
        names = os.listdir("/proc")
    except OSError:
        return {}
    table = {}
    for name in names:
        if name.isdigit():
            stat = proc_stat(name)
            if stat is not None:  # else it exited mid-scan
                table[int(name)] = stat
    return table


def _children(table):
    """ppid -> [pid, ...] of a proc_table(), each list sorted."""
    children = {}
    for child, (_, ppid, _) in table.items():
        children.setdefault(ppid, []).append(child)
    for pids in children.values():
        pids.sort()
    return children


def descendants(pid: int, table: Optional[Dict[int, Tuple[str, int, int]]] = None) -> List[int]:
    """The pids below 'pid'.

    :param table: a proc_table(); None: a fresh one
    :return: the pids
    """
    children = _children(proc_table() if table is None else table)
    found, todo = [], list(children.get(pid, ()))
    while todo:
        child = todo.pop()
        found.append(child)
        todo.extend(children.get(child, ()))
    return found


def descendant_tree(
    pid: int, table: Optional[Dict[int, Tuple[str, int, int]]] = None
) -> List[Tuple[int, int]]:
    """The processes below 'pid', in the order 'ps axf' draws them: depth
    first, siblings by pid.

    :param table: a proc_table(); None: a fresh one
    :return: [(depth, pid), ...], depth 1 for its children
    """
    children = _children(proc_table() if table is None else table)
    found, todo = [], [(1, child) for child in reversed(children.get(pid, ()))]
    while todo:
        depth, child = todo.pop()
        found.append((depth, child))
        todo.extend((depth + 1, c) for c in reversed(children.get(child, ())))
    return found


def cmdline(pid: Union[int, str]) -> str:
    """The process's command line.

    :return: e.g. 'sleep 5'; its '[name]' when it has none (a kernel thread,
        a zombie); '' if it is gone
    """
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            args = f.read().rstrip(b"\0").split(b"\0")
    except OSError:
        return ""
    line = " ".join(a.decode(errors="replace") for a in args if a)
    if line:
        return line
    name = comm(pid)
    return f"[{name}]" if name else ""


def alive(pid: int) -> bool:
    """Whether 'pid' is alive.

    :return: True if it exists and is not a zombie
    """
    stat = proc_stat(pid)
    return stat is not None and stat[0] != "Z"


def comm(pid: Union[int, str]) -> str:
    """The process's name.

    :return: e.g. 'bash'; '' if it is gone
    """
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip()
    except OSError:
        return ""


def pane_pids(pane_pid: int) -> List[int]:
    """What a pane runs.

    :param pane_pid: the pane's own process
    :return: a shell's descendants (the shell itself stays), or the pane's
        own process and its descendants
    """
    found = descendants(pane_pid)
    return found if comm(pane_pid) in SHELLS else [pane_pid] + found


def idle_shell(pane_pid: int) -> Optional[int]:
    """The interactive shell a pane runs, if it waits at its prompt: what has
    the terminal (the foreground group) is a shell below the pane's own
    process, leading its group, with no children, and not running a script
    or '-c'. It ignores SIGINT and SIGTERM; a hangup ends it.

    :param pane_pid: the pane's own process
    :return: the shell's pid; None if there is none
    """
    try:
        with open(f"/proc/{pane_pid}/stat") as f:
            tpgid = int(f.read().rsplit(")", 1)[1].split()[5])
    except (OSError, ValueError, IndexError):
        return None
    if comm(tpgid) not in SHELLS:
        return None
    table = proc_table()
    if tpgid not in descendants(pane_pid, table):
        return None
    if table[tpgid][2] != tpgid or any(ppid == tpgid for _, ppid, _ in table.values()):
        return None
    return tpgid if _interactive(cmdline(tpgid).split()[1:]) else None


def _interactive(args: List[str]) -> bool:
    """Whether a shell's arguments leave it reading commands from its
    terminal: no '-c', and no script unless '-s'. A cmdline has no quoting:
    good enough for a shell typed or started as 'bash'."""
    flags, value = "", False
    for i, arg in enumerate(args):
        if value:
            value = False
        elif arg in ("--rcfile", "--init-file", "-o", "+o", "-O", "+O"):
            value = True
        elif arg == "--" or arg[:1] not in ("-", "+"):
            script = arg != "--" or i + 1 < len(args)
            return "c" not in flags and ("s" in flags or not script)
        elif arg[1:2] != "-":
            flags += arg[1:]
    return "c" not in flags


# ---------- psutil ----------


def proc_alive(proc: "psutil.Process") -> bool:
    """Whether 'proc' is alive. psutil's is_running() is True for a zombie.

    :return: True if it is still running and not a zombie
    """
    import psutil

    try:
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def pane_process(pane: "Pane") -> Optional["psutil.Process"]:
    """The pane's own process (an exec pane's command).

    :return: the psutil.Process, or None if it is gone
    """
    import psutil

    try:
        return psutil.Process(int(pane.pane_pid))
    except (psutil.NoSuchProcess, ValueError, TypeError):
        return None


def get_child_pids(parent_pid: int, recursive: bool = False) -> list:
    """The pids of 'parent_pid''s children.

    :param recursive: theirs too
    :return: the pids; [] if 'parent_pid' doesn't exist
    """
    import psutil

    try:
        parent = psutil.Process(parent_pid)
    except psutil.NoSuchProcess:
        return []
    return [p.pid for p in parent.children(recursive=recursive)]


def pane_child_processes(pane: "Pane") -> list:
    """Running descendants of a pane's process (whatever its shell runs),
    excluding that process itself.

    :return: psutil.Process objects; [] if the pane's process is gone
    """
    root = pane_process(pane)
    if root is None:
        return []
    return [p for p in root.children(recursive=True) if p.is_running()]


def get_session_pids(session: "Session") -> dict:
    """What runs in each pane of 'session'.

    Idle panes, and windows with only idle panes, are left out.

    :return: {window name: {pane id: [pid, ...]}}
    """
    result = {}
    for window in session.windows:
        panes = {pane.id: [p.pid for p in pane_child_processes(pane)] for pane in window.panes}
        panes = {pane_id: pids for pane_id, pids in panes.items() if pids}
        if panes:
            result[window.name] = panes
    return result
