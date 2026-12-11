# SPDX-License-Identifier: AGPL-3.0-or-later
"""move_aside.py (tamper 1): the file moved aside is the file that was checked, or nothing moves.

The race: the old tamper 1 checked the filestore path (-f, ! -L, realpath) and then ran `mv` on the same path. A
swap between the two (a symlink or another file put at that name) moved the swapped object. The hook below puts
that swap exactly in the window between the check and the rename, so the test is deterministic."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import move_aside  # noqa: E402

NAME = "ab/" + "0123456789abcdef" * 2 + "01234567"  # 2 + 40 hex characters


def read(path):
    with open(path, "rb") as f:
        return f.read()


def store(root, name=NAME, data=b"attachment bytes"):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


class MoveAside(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(os.path.realpath(self.tmp.name), "filestore", "mig")
        os.makedirs(self.root)
        self.outside = os.path.join(os.path.realpath(self.tmp.name), "outside.txt")
        with open(self.outside, "wb") as f:
            f.write(b"not part of the filestore")

    def tearDown(self):
        self.tmp.cleanup()

    def path(self, name=NAME):
        return os.path.join(self.root, name)

    def test_aside_and_back_round_trip_the_file(self):
        store(self.root)
        move_aside.aside(self.root, NAME)
        self.assertFalse(os.path.exists(self.path()))
        self.assertEqual(read(self.path() + move_aside.SUFFIX), b"attachment bytes")
        move_aside.back(self.root, NAME)
        self.assertEqual(read(self.path()), b"attachment bytes")
        self.assertFalse(os.path.exists(self.path() + move_aside.SUFFIX))

    def test_a_file_swapped_for_another_between_check_and_move_is_put_back(self):
        store(self.root, data=b"the file that was checked")

        def swap():
            os.unlink(self.path())
            store(self.root, data=b"a different file put in its place")

        with self.assertRaises(move_aside.Refused):
            move_aside.aside(self.root, NAME, before_move=swap)
        self.assertEqual(read(self.path()), b"a different file put in its place")
        self.assertFalse(os.path.exists(self.path() + move_aside.SUFFIX))

    def test_a_symlink_put_in_place_between_check_and_move_is_not_followed_or_moved_away(self):
        store(self.root)

        def swap():
            os.unlink(self.path())
            os.symlink(self.outside, self.path())

        with self.assertRaises(move_aside.Refused):
            move_aside.aside(self.root, NAME, before_move=swap)
        self.assertTrue(os.path.islink(self.path()))
        self.assertEqual(read(self.outside), b"not part of the filestore")
        self.assertFalse(os.path.lexists(self.path() + move_aside.SUFFIX))

    def test_an_existing_backup_is_never_replaced(self):
        store(self.root)
        store(self.root, name=NAME + move_aside.SUFFIX, data=b"an earlier backup")
        with self.assertRaises(move_aside.Refused):
            move_aside.aside(self.root, NAME)
        self.assertEqual(read(self.path() + move_aside.SUFFIX), b"an earlier backup")
        self.assertEqual(read(self.path()), b"attachment bytes")

    def test_a_symlinked_file_is_refused(self):
        store(self.root, name=NAME + ".real")
        os.symlink(self.path() + ".real", self.path())
        with self.assertRaises(move_aside.Refused):
            move_aside.aside(self.root, NAME)
        self.assertTrue(os.path.islink(self.path()))

    def test_a_symlinked_prefix_directory_is_refused(self):
        other = os.path.join(os.path.realpath(self.tmp.name), "elsewhere")
        os.makedirs(os.path.join(other, "ab"))
        with open(os.path.join(other, NAME), "wb") as f:
            f.write(b"elsewhere")
        os.symlink(os.path.join(other, "ab"), os.path.join(self.root, "ab"))
        with self.assertRaises(move_aside.Refused):
            move_aside.aside(self.root, NAME)
        self.assertEqual(read(os.path.join(other, NAME)), b"elsewhere")

    def test_a_root_that_is_a_link_is_refused(self):
        link = os.path.join(os.path.realpath(self.tmp.name), "link")
        os.symlink(self.root, link)
        store(self.root)
        with self.assertRaises(move_aside.Refused):
            move_aside.aside(link, NAME)
        self.assertTrue(os.path.exists(self.path()))

    def test_a_fifo_at_the_name_is_refused_without_blocking(self):
        # a blocking open of a FIFO with no writer never returns, so the proof would hang before fstat refuses it
        # Run in a child with a deadline: the old open hangs and is killed, the new one refuses at once.
        import subprocess
        os.makedirs(os.path.dirname(self.path()), exist_ok=True)
        os.mkfifo(self.path())
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "move_aside.py")
        try:
            r = subprocess.run([sys.executable, "-I", script, "aside", self.root, NAME], capture_output=True, text=True, timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("move_aside blocked on a FIFO")
        self.assertEqual(r.returncode, 1, r)
        self.assertIn("not a regular file", r.stderr)
        self.assertTrue(os.path.exists(self.path()))

    def test_a_name_outside_odoos_form_is_refused(self):
        for bad in ("../outside.txt", "abc/0123", "ab/" + "G" * 40):
            with self.assertRaises(move_aside.Refused):
                move_aside.aside(self.root, bad)


if __name__ == "__main__":
    unittest.main()
