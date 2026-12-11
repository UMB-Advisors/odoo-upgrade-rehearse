#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Move one filestore file aside and back, without trusting a check made before the move (tamper 1).

    move_aside.py aside ROOT NAME   ROOT/NAME (NAME = xx/<40 hex>) -> ROOT/NAME.rehearsebak
    move_aside.py back  ROOT NAME   ROOT/NAME.rehearsebak -> ROOT/NAME

The check and the move are not two path lookups. ROOT and its prefix directory are opened once with
O_NOFOLLOW, the file is opened O_NOFOLLOW and its (dev, inode) recorded, and the rename runs inside those
directory fds (renameat2 with RENAME_NOREPLACE, so an existing backup is never overwritten). The entry that
actually moved is then stat'ed again: if it is not the inode that was opened, it is renamed back and the call
is refused. Nothing is ever unlinked, so a swapped object is at worst moved and returned.

Exit 0: moved. Exit 1: refused, with the reason on stderr; the entry is left where it was.
"""
import ctypes
import errno
import os
import re
import stat
import sys

NAME = re.compile(r"^[0-9a-f]{2}/[0-9a-f]{40}$")
SUFFIX = ".rehearsebak"
RENAME_NOREPLACE = 1
_AT_FDCWD = -100
_renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
_renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]


class Refused(Exception):
    pass


def _rename_noreplace(dfd, src, dst):
    if _renameat2(dfd, os.fsencode(src), dfd, os.fsencode(dst), RENAME_NOREPLACE) != 0:
        err = ctypes.get_errno()
        raise Refused(f"rename {src} -> {dst}: {os.strerror(err)}")


def _open_root(root, name):
    """The filestore root (a real directory, not a link) and the prefix directory of NAME, both open fds."""
    real = os.path.realpath(root)
    if real != os.path.abspath(root):
        raise Refused(f"{root} is not a real path (it resolves to {real})")
    rfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        dfd = os.open(name.split("/")[0], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=rfd)
    except OSError as e:
        os.close(rfd)
        raise Refused(f"prefix directory of {name}: {e.strerror}")
    return rfd, dfd


def _move(root, base, src, dst, before_move=None):
    """Move the regular file src to dst (both "xx/<sha1>" names in one prefix dir of root) and prove the moved entry
    is the one opened. base is the Odoo name both are derived from; it must be Odoo's form."""
    if not NAME.match(base):
        raise Refused(f"{base!r} is not Odoo's form xx/<sha1>")
    rfd, dfd = _open_root(root, base)
    try:
        leaf = src.split("/")[1]
        dst_leaf = dst.split("/")[1]
        try:
            # O_NONBLOCK: a FIFO at the name opens at once and fails the regular-file check, instead of blocking the
            # proof on a writer that never comes; a regular file ignores the flag
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except OSError as e:
            raise Refused(f"open {src}: {e.strerror}")
        try:  # fd stays open to the end: the inode cannot be freed, so no swapped file can reuse its number
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Refused(f"{src} is not a regular file")
            if before_move:  # test hook: the window between the check and the move
                before_move()
            _rename_noreplace(dfd, leaf, dst_leaf)
            moved = os.stat(dst_leaf, dir_fd=dfd, follow_symlinks=False)
            if not stat.S_ISREG(moved.st_mode) or (moved.st_dev, moved.st_ino) != (st.st_dev, st.st_ino):
                _rename_noreplace(dfd, dst_leaf, leaf)  # put back whatever was moved; the original name is free
                raise Refused(f"{src} changed between the check and the move; the entry moved was not the file checked")
        finally:
            os.close(fd)
    finally:
        os.close(dfd)
        os.close(rfd)


def aside(root, name, before_move=None):
    _move(root, name, name, name + SUFFIX, before_move)


def back(root, name):
    _move(root, name, name + SUFFIX, name)


def main(argv):
    if len(argv) != 4 or argv[1] not in ("aside", "back"):
        print("usage: move_aside.py aside|back ROOT NAME", file=sys.stderr)
        return 2
    _, verb, root, name = argv
    try:
        (aside if verb == "aside" else back)(root, name)
    except Refused as e:
        print(f"move_aside: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"move_aside: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
