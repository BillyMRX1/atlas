"""Forbids this program and every child of it to start a program outside the folders it was given (Landlock, Linux only)."""
import os
import struct
import sys

USAGE = "usage: onlyrun.py FOLDER... -- CMD ARG..."

CREATE_RULESET = 444
ADD_RULE = 445
RESTRICT_SELF = 446
ACCESS_FS_EXECUTE = 1
RULESET_ATTR_SIZE = 8
PR_SET_NO_NEW_PRIVS = 38


def _usage():
    sys.stderr.write(USAGE + "\n")
    raise SystemExit(2)


def _fail(reason):
    sys.stderr.write("onlyrun: cannot limit programs: %s\n" % reason)
    raise SystemExit(126)


def _limit(folders):
    if not hasattr(os, "O_PATH"):
        _fail("this needs Linux")

    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)

    # 1. The kernel must know Landlock, and its first version handles the file system.
    abi = libc.syscall(ctypes.c_long(CREATE_RULESET), None, ctypes.c_long(0), ctypes.c_long(1))
    if abi < 0:
        _fail("no Landlock: " + os.strerror(ctypes.get_errno()))
    if abi < 1:
        _fail("Landlock is older than version 1")

    # 2. One ruleset, handling one right: starting a program.
    attr = ctypes.c_uint64(ACCESS_FS_EXECUTE)
    fd = libc.syscall(ctypes.c_long(CREATE_RULESET), ctypes.byref(attr),
                      ctypes.c_size_t(RULESET_ATTR_SIZE), ctypes.c_long(0))
    if fd < 0:
        _fail("cannot make a ruleset: " + os.strerror(ctypes.get_errno()))

    # 3. Every folder may start programs. Everything else is refused by the kernel.
    # struct landlock_path_beneath_attr, packed by hand: a Structure with _pack_ warns on newer Pythons.
    for folder in folders:
        try:
            parent_fd = os.open(folder, os.O_PATH)
        except OSError as e:
            _fail("%s: %s" % (folder, os.strerror(e.errno)))
        rule = ctypes.create_string_buffer(struct.pack("=Qi", ACCESS_FS_EXECUTE, parent_fd), 12)
        made = libc.syscall(ctypes.c_long(ADD_RULE), ctypes.c_long(fd), ctypes.c_long(ACCESS_FS_EXECUTE),
                            rule, ctypes.c_long(0))
        if made < 0:
            _fail("%s: %s" % (folder, os.strerror(ctypes.get_errno())))

    # 4. No new privileges, then the limit holds for this program and every child of it.
    if libc.prctl(ctypes.c_long(PR_SET_NO_NEW_PRIVS), ctypes.c_long(1),
                  ctypes.c_long(0), ctypes.c_long(0), ctypes.c_long(0)) < 0:
        _fail("cannot give up new privileges: " + os.strerror(ctypes.get_errno()))
    if libc.syscall(ctypes.c_long(RESTRICT_SELF), ctypes.c_long(fd), ctypes.c_long(0)) < 0:
        _fail("cannot close the door: " + os.strerror(ctypes.get_errno()))


def main():
    argv = sys.argv[1:]
    if "--" not in argv:
        _usage()
    at = argv.index("--")
    folders, rest = argv[:at], argv[at + 1:]
    if not folders or not rest:
        _usage()
    if not all(os.path.isabs(folder) for folder in folders):
        _usage()

    _limit(folders)

    cmd = rest[0]
    try:
        os.execvp(rest[0], rest)
    except OSError as e:
        sys.stderr.write("onlyrun: cannot start %s: %s\n" % (cmd, e.strerror))
        raise SystemExit(126)


if __name__ == "__main__":
    main()
