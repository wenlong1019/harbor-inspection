"""Linux CLI launcher. Landlock limits reads to the runtime plus one disposable review."""
import ctypes
import os
from pathlib import Path
import platform
import sys


def restrict(executable):
    if sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"):
        raise RuntimeError("CLI 审核需支持 Landlock 的 Linux")
    libc = ctypes.CDLL(None, use_errno=True)

    def checked(result):
        if result < 0:
            error = ctypes.get_errno()
            raise OSError(error, "Landlock: " + os.strerror(error))
        return result

    abi = checked(libc.syscall(444, 0, 0, 1))
    # ABI v1 has 13 filesystem rights, v2 adds REFER and v3 adds TRUNCATE.
    rights = ctypes.c_uint64((1 << (13 + min(2, abi - 1))) - 1)
    rules = checked(libc.syscall(444, ctypes.byref(rights), ctypes.sizeof(rights), 0))

    class PathRule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("access", ctypes.c_uint64), ("parent_fd", ctypes.c_int)]

    def allow(path, access=1 | 4 | 8):
        if not path.exists():
            return
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            rule = PathRule(access if path.is_dir() else access & 7, fd)
            checked(libc.syscall(445, rules, 1, ctypes.byref(rule), 0))
        finally:
            os.close(fd)

    for path in ("/usr", "/lib", "/lib64", "/bin", "/etc/ssl", "/etc/hosts", "/etc/resolv.conf",
                 "/etc/nsswitch.conf", "/etc/ld.so.cache", "/etc/localtime", "/etc/passwd",
                 "/etc/group", "/etc/os-release", "/dev/urandom", "/dev/random", "/sys/devices/system/cpu",
                 "/proc/meminfo", "/proc/cpuinfo", "/proc/stat", "/proc/version"):
        allow(Path(path))
    exe = Path(executable)
    allow(exe)
    if exe.name == "codex":
        allow(exe.resolve().with_name("codex-code-mode-host"))
    # npm shims need the node binary and the installed package, never all of HOME.
    for parent in exe.resolve().parents:
        if parent.name == "node_modules":
            allow(parent)
            break
    allow(exe.parent / "node")
    allow(Path("/dev/null"), 6)
    allow(Path.cwd(), rights.value)
    checked(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
    checked(libc.syscall(446, rules, 0))
    os.close(rules)


if __name__ == "__main__":
    restrict(sys.argv[1])
    os.execv(sys.argv[1], sys.argv[1:])
