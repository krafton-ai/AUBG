"""What a game with an agent CLI needs from Windows and Python does not offer: a folder
no other user can read, a lock that ends with its process, and an end for every process
the agent started. Standard library only (``ctypes``); used on Windows alone, where
nothing here is skipped: a call that fails raises OSError and no game starts."""

from __future__ import annotations

import ctypes
import os
import stat
import subprocess
from ctypes import wintypes
from pathlib import Path
from typing import Any

#: The system and the administrators, who can read every file of the machine anyway.
SYSTEM, ADMINISTRATORS = "S-1-5-18", "S-1-5-32-544"
#: "The owner of this file": what Python's own ``mkdir(mode=0o700)`` allows.
OWNER_RIGHTS = "S-1-3-4"

_SE_FILE_OBJECT = 1
_OWNER, _DACL, _PROTECTED_DACL = 0x1, 0x4, 0x80000000
_ALLOWED_ACE, _DENIED_ACE = 0, 1
_TOKEN_QUERY, _TOKEN_USER = 0x8, 1
_CREATE_SUSPENDED = 0x4
_THREAD_SUSPEND_RESUME, _SNAP_THREAD = 0x2, 0x4
_KILL_ON_JOB_CLOSE, _EXTENDED_LIMITS = 0x2000, 9
_READ_WRITE, _SHARE_ALL, _CREATE_NEW = 0xC0000000, 0x7, 1
_INVALID = ctypes.c_void_p(-1).value
#: Which byte of a lock file is locked: far behind its text, because Windows lets no
#: other process read a locked byte.
_LOCK_AT = 1 << 20


class _Ace(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_ubyte),
        ("flags", ctypes.c_ubyte),
        ("size", wintypes.WORD),
        ("mask", wintypes.DWORD),
        ("sid", wintypes.DWORD),  # the first bytes of the SID
    ]


class _AclSize(ctypes.Structure):
    _fields_ = [
        ("count", wintypes.DWORD),
        ("in_use", wintypes.DWORD),
        ("free", wintypes.DWORD),
    ]


class _Thread(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("thread", wintypes.DWORD),
        ("process", wintypes.DWORD),
        ("priority", wintypes.LONG),
        ("delta", wintypes.LONG),
        ("flags", wintypes.DWORD),
    ]


class _JobLimits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION; only ``flags`` is used."""

    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("min_set", ctypes.c_size_t),
        ("max_set", ctypes.c_size_t),
        ("processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
        ("io", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


def _dll(name: str) -> Any:
    """``name`` with Windows' own error kept for :func:`_failed`."""
    return ctypes.WinDLL(name, use_last_error=True)  # type: ignore[attr-defined]


def _failed(what: str, code: int | None = None) -> OSError:
    number = ctypes.get_last_error() if code is None else code  # type: ignore[attr-defined]
    return OSError(f"{what}: Windows error {number}")


def _call(lib: Any, name: str, result: Any, *kinds: Any) -> Any:
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, list(kinds)
    return fn


def _close(handle: Any) -> None:
    _call(_dll("kernel32"), "CloseHandle", wintypes.BOOL, wintypes.HANDLE)(handle)


def _free(pointer: Any) -> None:
    _call(_dll("kernel32"), "LocalFree", ctypes.c_void_p, ctypes.c_void_p)(pointer)


def _sid_text(sid: Any) -> str:
    text = wintypes.LPWSTR()
    fn = _call(
        _dll("advapi32"),
        "ConvertSidToStringSidW",
        wintypes.BOOL,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.LPWSTR),
    )
    if not fn(sid, ctypes.byref(text)):
        raise _failed("cannot read a user id")
    try:
        return str(text.value)
    finally:
        _free(text)


def user_sid() -> str:
    """The id of the user this process runs as (``S-1-5-21-...``)."""
    kernel32, advapi32 = _dll("kernel32"), _dll("advapi32")
    me = _call(kernel32, "GetCurrentProcess", wintypes.HANDLE)()
    token = wintypes.HANDLE()
    open_token = _call(
        advapi32,
        "OpenProcessToken",
        wintypes.BOOL,
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    )
    if not open_token(me, _TOKEN_QUERY, ctypes.byref(token)):
        raise _failed("cannot read this process's user")
    try:
        # TOKEN_USER: a pointer to the SID, which follows it in the same buffer.
        room = ctypes.create_string_buffer(256)
        used = wintypes.DWORD()
        info = _call(
            advapi32,
            "GetTokenInformation",
            wintypes.BOOL,
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        if not info(token, _TOKEN_USER, room, len(room), ctypes.byref(used)):
            raise _failed("cannot read this process's user")
        return _sid_text(ctypes.c_void_p.from_buffer(room).value)
    finally:
        _close(token)


def who_can_open(path: Path) -> tuple[str, set[str]]:
    """The owner of ``path`` and every user or group that has some right to it, by id
    (names are translated on a Windows in another language). OSError when ``path`` has
    no such list (a FAT or exFAT drive) or one this does not understand."""
    advapi32 = _dll("advapi32")
    owner, dacl, whole = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    pointer = ctypes.POINTER(ctypes.c_void_p)
    get = _call(
        advapi32,
        "GetNamedSecurityInfoW",
        wintypes.DWORD,
        wintypes.LPCWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        pointer,
        pointer,
        pointer,
        pointer,
        pointer,
    )
    code = get(
        str(path),
        _SE_FILE_OBJECT,
        _OWNER | _DACL,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(whole),
    )
    if code:
        raise _failed(f"cannot read who may open {path}", code)
    try:
        if not dacl.value or not owner.value:
            raise OSError(f"every user may open {path}")
        size = _AclSize()
        acl_info = _call(
            advapi32,
            "GetAclInformation",
            wintypes.BOOL,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_int,
        )
        if not acl_info(dacl, ctypes.byref(size), ctypes.sizeof(size), 2):
            raise _failed(f"cannot read who may open {path}")
        get_ace = _call(
            advapi32,
            "GetAce",
            wintypes.BOOL,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(_Ace)),
        )
        allowed: set[str] = set()
        for i in range(size.count):
            ace = ctypes.POINTER(_Ace)()
            if not get_ace(dacl, i, ctypes.byref(ace)):
                raise _failed(f"cannot read who may open {path}")
            kind = ace.contents.type
            if kind == _DENIED_ACE:
                continue
            if kind != _ALLOWED_ACE:
                raise OSError(f"{path} has a right of an unknown kind ({kind})")
            sid = ctypes.addressof(ace.contents) + _Ace.sid.offset
            allowed.add(_sid_text(sid))
        return _sid_text(owner), allowed
    finally:
        _free(whole)


def check_private(path: Path) -> None:
    """OSError unless only this user, the system and the administrators may open
    ``path``, and one of them owns it."""
    ours = {user_sid(), SYSTEM, ADMINISTRATORS}
    owner, allowed = who_can_open(path)
    others = ({owner} | allowed) - ours - {OWNER_RIGHTS}
    if others:
        raise OSError(f"other users may open {path}: {', '.join(sorted(others))}")


def make_private(folder: Path) -> None:
    """Let only this user, the system and the administrators open ``folder`` (still
    empty) and all that is made in it later, and read that back."""
    advapi32 = _dll("advapi32")
    text = "D:P" + "".join(
        f"(A;OICI;FA;;;{sid})" for sid in (user_sid(), SYSTEM, ADMINISTRATORS)
    )
    whole = ctypes.c_void_p()
    pointer = ctypes.POINTER(ctypes.c_void_p)
    parse = _call(
        advapi32,
        "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        wintypes.BOOL,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        pointer,
        ctypes.c_void_p,
    )
    if not parse(text, 1, ctypes.byref(whole), None):
        raise _failed(f"cannot make {folder} private")
    try:
        there, dacl, default = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
        get = _call(
            advapi32,
            "GetSecurityDescriptorDacl",
            wintypes.BOOL,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.BOOL),
            pointer,
            ctypes.POINTER(wintypes.BOOL),
        )
        if not get(
            whole, ctypes.byref(there), ctypes.byref(dacl), ctypes.byref(default)
        ):
            raise _failed(f"cannot make {folder} private")
        put = _call(
            advapi32,
            "SetNamedSecurityInfoW",
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.c_int,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        code = put(
            str(folder),
            _SE_FILE_OBJECT,
            _DACL | _PROTECTED_DACL,
            None,
            None,
            dacl,
            None,
        )
        if code:
            raise _failed(f"cannot make {folder} private", code)
    finally:
        _free(whole)
    check_private(folder)


def is_link(path: Path) -> bool:
    """Whether ``path`` is a symbolic link or a junction (or anything else that stands
    for another place). A missing file is none."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT) or path.is_symlink()


class Job:
    """A Windows job object: every process in it, and every one those start, ends when
    its last handle closes. Only this process has one, so they end with it too."""

    def __init__(self) -> None:
        kernel32 = _dll("kernel32")
        make = _call(
            kernel32,
            "CreateJobObjectW",
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.LPCWSTR,
        )
        self._handle = make(None, None)
        if not self._handle:
            raise _failed("cannot make a job object")
        limits = _JobLimits(flags=_KILL_ON_JOB_CLOSE)
        put = _call(
            kernel32,
            "SetInformationJobObject",
            wintypes.BOOL,
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        )
        if not put(
            self._handle, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = _failed("cannot set up a job object")
            self.close()
            raise error

    def add(self, process: int) -> None:
        put = _call(
            _dll("kernel32"),
            "AssignProcessToJobObject",
            wintypes.BOOL,
            wintypes.HANDLE,
            wintypes.HANDLE,
        )
        if not put(self._handle, process):
            raise _failed("cannot put the agent in a job object")

    def close(self) -> None:
        """End every process in it."""
        handle, self._handle = self._handle, None
        if handle:
            _close(handle)


def _resume(pid: int) -> None:
    """Let the one thread of the suspended process ``pid`` run."""
    kernel32 = _dll("kernel32")
    snapshot = _call(
        kernel32,
        "CreateToolhelp32Snapshot",
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
    )(_SNAP_THREAD, 0)
    if snapshot in (None, _INVALID):
        raise _failed("cannot list the agent's threads")
    kinds = (wintypes.HANDLE, ctypes.POINTER(_Thread))
    first = _call(kernel32, "Thread32First", wintypes.BOOL, *kinds)
    following = _call(kernel32, "Thread32Next", wintypes.BOOL, *kinds)
    open_thread = _call(
        kernel32,
        "OpenThread",
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    )
    resume = _call(kernel32, "ResumeThread", wintypes.DWORD, wintypes.HANDLE)
    resumed = 0
    try:
        entry = _Thread(size=ctypes.sizeof(_Thread))
        more = first(snapshot, ctypes.byref(entry))
        while more:
            if entry.process == pid:
                thread = open_thread(_THREAD_SUSPEND_RESUME, False, entry.thread)
                if not thread:
                    raise _failed("cannot start the agent's thread")
                try:
                    if resume(thread) == 0xFFFFFFFF:
                        raise _failed("cannot start the agent's thread")
                finally:
                    _close(thread)
                resumed += 1
            more = following(snapshot, ctypes.byref(entry))
    finally:
        _close(snapshot)
    if not resumed:
        raise OSError("the agent's thread was not found")


class JobPopen(subprocess.Popen[Any]):
    """A program in a :class:`Job` of its own. It starts suspended and runs only once
    it is in the job, so it cannot start a process outside it."""

    def __init__(self, args: list[str], **kwargs: Any) -> None:
        self.job = Job()
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
        try:
            super().__init__(args, **kwargs)
        except BaseException:
            self.job.close()
            raise
        try:
            self.job.add(int(self._handle))  # type: ignore[attr-defined]
            _resume(self.pid)
        except BaseException:
            self.kill()
            self.job.close()
            self.wait()
            for pipe in (self.stdin, self.stdout, self.stderr):
                if pipe is not None:
                    pipe.close()
            raise


def new_locked(path: Path) -> int:
    """A descriptor of the new file ``path``, locked until it is closed or this process
    ends. The file can be renamed and deleted while it is open, which a file opened by
    Python itself cannot."""
    import msvcrt  # noqa: PLC0415  (Windows only)

    make = _call(
        _dll("kernel32"),
        "CreateFileW",
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    handle = make(str(path), _READ_WRITE, _SHARE_ALL, None, _CREATE_NEW, 0x80, None)
    if handle in (None, _INVALID):
        raise _failed(f"cannot make {path}")
    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    fd: int = msvcrt.open_osfhandle(handle, flags)  # type: ignore[attr-defined]
    try:
        lock(fd)
    except OSError:
        os.close(fd)
        raise
    return fd


def lock(fd: int) -> None:
    """Take the lock of ``fd`` now, or OSError while another process has it."""
    import msvcrt  # noqa: PLC0415  (Windows only)

    os.lseek(fd, _LOCK_AT, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
