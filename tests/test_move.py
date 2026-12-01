from __future__ import unicode_literals

import unittest

try:
    from unittest import mock
except ImportError:
    import mock

from parameterized import parameterized, parameterized_class

import fs.move
from fs import open_fs
from fs.errors import (
    DirectoryExpected,
    FSError,
    InvalidPath,
    ResourceInvalid,
    ResourceNotFound,
    ResourceReadOnly,
)
from fs.memoryfs import MemoryFS
from fs.path import join
from fs.wrap import read_only


@parameterized_class(("preserve_time",), [(True,), (False,)])
class TestMoveCheckTime(unittest.TestCase):
    def test_move_fs(self):
        namespaces = ("details", "modified")

        src_fs = open_fs("mem://")
        src_fs.makedirs("foo/bar")
        src_fs.touch("test.txt")
        src_fs.touch("foo/bar/baz.txt")
        src_file1_info = src_fs.getinfo("test.txt", namespaces)
        src_file2_info = src_fs.getinfo("foo/bar/baz.txt", namespaces)

        dst_fs = open_fs("mem://")
        dst_fs.create("test.txt")
        dst_fs.setinfo("test.txt", {"details": {"modified": 1000000}})

        fs.move.move_fs(src_fs, dst_fs, preserve_time=self.preserve_time)

        self.assertTrue(src_fs.isempty("/"))
        self.assertTrue(dst_fs.isdir("foo/bar"))
        self.assertTrue(dst_fs.isfile("test.txt"))
        self.assertTrue(dst_fs.isfile("foo/bar/baz.txt"))

        if self.preserve_time:
            dst_file1_info = dst_fs.getinfo("test.txt", namespaces)
            dst_file2_info = dst_fs.getinfo("foo/bar/baz.txt", namespaces)
            self.assertEqual(dst_file1_info.modified, src_file1_info.modified)
            self.assertEqual(dst_file2_info.modified, src_file2_info.modified)

    def test_move_file(self):
        namespaces = ("details", "modified")
        with open_fs("mem://") as src_fs, open_fs("mem://") as dst_fs:
            src_fs.writetext("source.txt", "Source")
            src_fs_file_info = src_fs.getinfo("source.txt", namespaces)
            fs.move.move_file(
                src_fs,
                "source.txt",
                dst_fs,
                "dest.txt",
                preserve_time=self.preserve_time,
            )
            self.assertFalse(src_fs.exists("source.txt"))
            self.assertEqual(dst_fs.readtext("dest.txt"), "Source")

            if self.preserve_time:
                dst_fs_file_info = dst_fs.getinfo("dest.txt", namespaces)
                self.assertEqual(src_fs_file_info.modified, dst_fs_file_info.modified)

    def test_move_dir(self):
        namespaces = ("details", "modified")

        src_fs = open_fs("mem://")
        src_fs.makedirs("foo/bar")
        src_fs.touch("test.txt")
        src_fs.touch("foo/bar/baz.txt")
        src_file2_info = src_fs.getinfo("foo/bar/baz.txt", namespaces)

        dst_fs = open_fs("mem://")
        dst_fs.create("test.txt")
        dst_fs.setinfo("test.txt", {"details": {"modified": 1000000}})

        fs.move.move_dir(src_fs, "/foo", dst_fs, "/", preserve_time=self.preserve_time)

        self.assertFalse(src_fs.exists("foo"))
        self.assertTrue(src_fs.isfile("test.txt"))
        self.assertTrue(dst_fs.isdir("bar"))
        self.assertTrue(dst_fs.isfile("bar/baz.txt"))

        if self.preserve_time:
            dst_file2_info = dst_fs.getinfo("bar/baz.txt", namespaces)
            self.assertEqual(dst_file2_info.modified, src_file2_info.modified)


class TestMove(unittest.TestCase):
    def test_move_file_tempfs(self):
        with open_fs("temp://") as src, open_fs("temp://") as dst:
            src_dir = src.makedir("Some subfolder")
            src_dir.writetext("file.txt", "Content")
            dst_dir = dst.makedir("dest dir")
            fs.move.move_file(src_dir, "file.txt", dst_dir, "target.txt")
            self.assertFalse(src.exists("Some subfolder/file.txt"))
            self.assertEqual(dst.readtext("dest dir/target.txt"), "Content")

    def test_move_file_fs_urls(self):
        # create a temp dir to work on
        with open_fs("temp://") as tmp:
            path = tmp.getsyspath("/")
            tmp.makedir("subdir_src")
            tmp.writetext("subdir_src/file.txt", "Content")
            tmp.makedir("subdir_dst")
            fs.move.move_file(
                "osfs://" + join(path, "subdir_src"),
                "file.txt",
                "osfs://" + join(path, "subdir_dst"),
                "target.txt",
            )
            self.assertFalse(tmp.exists("subdir_src/file.txt"))
            self.assertEqual(tmp.readtext("subdir_dst/target.txt"), "Content")

    def test_move_file_same_fs_read_only_source(self):
        with open_fs("temp://") as tmp:
            path = tmp.getsyspath("/")
            tmp.writetext("file.txt", "Content")
            src = read_only(open_fs(path))
            dst = tmp.makedir("sub")
            with self.assertRaises(ResourceReadOnly):
                fs.move.move_file(src, "file.txt", dst, "target_file.txt")
            self.assertTrue(src.exists("file.txt"))
            self.assertFalse(
                dst.exists("target_file.txt"), "file should not have been copied over"
            )

    def test_move_file_read_only_mem_source(self):
        with open_fs("mem://") as src, open_fs("mem://") as dst:
            src.writetext("file.txt", "Content")
            dst_sub = dst.makedir("sub")
            src_ro = read_only(src)
            with self.assertRaises(ResourceReadOnly):
                fs.move.move_file(src_ro, "file.txt", dst_sub, "target.txt")
            self.assertTrue(src.exists("file.txt"))
            self.assertFalse(
                dst_sub.exists("target.txt"), "file should not have been copied over"
            )

    def test_move_file_read_only_mem_dest(self):
        with open_fs("mem://") as src, open_fs("mem://") as dst:
            src.writetext("file.txt", "Content")
            dst_ro = read_only(dst)
            with self.assertRaises(ResourceReadOnly):
                fs.move.move_file(src, "file.txt", dst_ro, "target.txt")
            self.assertTrue(src.exists("file.txt"))
            self.assertFalse(
                dst_ro.exists("target.txt"), "file should not have been copied over"
            )

    @parameterized.expand([(True,), (False,)])
    def test_move_file_cleanup_on_error(self, cleanup):
        with open_fs("mem://") as src, open_fs("mem://") as dst:
            src.writetext("file.txt", "Content")
            with mock.patch.object(src, "remove") as mck:
                mck.side_effect = FSError
                with self.assertRaises(FSError):
                    fs.move.move_file(
                        src,
                        "file.txt",
                        dst,
                        "target.txt",
                        cleanup_dst_on_error=cleanup,
                    )
            self.assertTrue(src.exists("file.txt"))
            self.assertEqual(not dst.exists("target.txt"), cleanup)


class TestMoveDirMerge(unittest.TestCase):
    """Tests for merging directories within the same `MemoryFS` volume."""

    def setUp(self):
        self.fs = MemoryFS()

    def tearDown(self):
        self.fs.close()

    def test_same_existing_directory_is_noop(self):
        self.fs.makedirs("foo/bar")
        self.fs.writebytes("foo/bar/baz", b"data")
        before = (self.fs.listdir("foo"), self.fs.listdir("foo/bar"))
        fs.move.move_dir(self.fs, "foo", self.fs, "foo")
        self.assertEqual((self.fs.listdir("foo"), self.fs.listdir("foo/bar")), before)
        self.assertTrue(self.fs.exists("foo/bar/baz"))

    def test_same_existing_directory_via_views_is_noop(self):
        self.fs.makedirs("foo/bar")
        self.fs.writebytes("foo/bar/baz", b"data")
        view = self.fs.opendir("foo")
        fs.move.move_dir(view, "bar", self.fs, "foo/bar")
        self.assertTrue(self.fs.exists("foo/bar/baz"))
        self.assertEqual(self.fs.readbytes("foo/bar/baz"), b"data")

    def test_same_missing_directory_is_not_found(self):
        with self.assertRaises(ResourceNotFound):
            fs.move.move_dir(self.fs, "missing", self.fs, "missing")

    def test_ancestor_is_invalid(self):
        self.fs.makedirs("foo/bar")
        with self.assertRaises(InvalidPath):
            fs.move.move_dir(self.fs, "foo", self.fs, "foo/bar")
        with self.assertRaises(InvalidPath):
            fs.move.move_dir(self.fs, "foo/bar", self.fs, "foo")

    def test_move_into_missing_destination(self):
        self.fs.makedirs("foo/bar")
        self.fs.writebytes("foo/bar/baz", b"data")
        fs.move.move_dir(self.fs, "foo", self.fs, "foo2")
        self.assertFalse(self.fs.exists("foo"))
        self.assertEqual(self.fs.readbytes("foo2/bar/baz"), b"data")

    def test_merges_into_existing_destination(self):
        self.fs.makedirs("foo/bar")
        self.fs.makedirs("dst/bar")
        self.fs.makedirs("dst/only_dst")
        self.fs.writebytes("foo/bar/baz", b"src")
        self.fs.writebytes("foo/only_src", b"src")
        self.fs.writebytes("dst/only_dst/file", b"dst")
        self.fs.writebytes("dst/bar/extra", b"dst")

        fs.move.move_dir(self.fs, "foo", self.fs, "dst")

        self.assertFalse(self.fs.exists("foo"))
        expected = ["bar", "only_dst", "only_src"]
        self.assertEqual(sorted(self.fs.listdir("dst")), expected)
        self.assertEqual(self.fs.readbytes("dst/bar/baz"), b"src")
        self.assertEqual(self.fs.readbytes("dst/bar/extra"), b"dst")
        self.assertEqual(self.fs.readbytes("dst/only_dst/file"), b"dst")
        self.assertEqual(self.fs.readbytes("dst/only_src"), b"src")

    def test_same_name_files_are_replaced(self):
        self.fs.makedirs("foo")
        self.fs.makedirs("dst")
        self.fs.writebytes("foo/file", b"src")
        self.fs.writebytes("dst/file", b"dst")
        fs.move.move_dir(self.fs, "foo", self.fs, "dst")
        self.assertEqual(self.fs.readbytes("dst/file"), b"src")

    def test_file_directory_collisions_are_invalid(self):
        self.fs.makedirs("foo/name")
        self.fs.makedirs("dst")
        self.fs.writebytes("dst/name", b"dst")
        with self.assertRaises(ResourceInvalid):
            fs.move.move_dir(self.fs, "foo", self.fs, "dst")
        # nothing was merged or removed: the destination file and the
        # source directory are both untouched.
        self.assertTrue(self.fs.isfile("dst/name"))
        self.assertEqual(self.fs.readbytes("dst/name"), b"dst")
        self.assertTrue(self.fs.isdir("foo/name"))

    def test_directory_file_collision_is_invalid(self):
        self.fs.makedirs("foo")
        self.fs.makedirs("dst/name")
        self.fs.writebytes("foo/name", b"src")
        with self.assertRaises(ResourceInvalid):
            fs.move.move_dir(self.fs, "foo", self.fs, "dst")
        self.assertTrue(self.fs.exists("dst/name"))

    def test_deep_collision_leaves_destination_untouched(self):
        self.fs.makedirs("foo/sub")
        self.fs.makedirs("dst/sub")
        self.fs.writebytes("foo/a", b"src")
        self.fs.writebytes("foo/sub/b", b"src")
        self.fs.writebytes("dst/a", b"dst")
        self.fs.writebytes("dst/sub/b", b"dst")
        self.fs.makedir("foo/sub/clash")
        self.fs.writebytes("dst/sub/clash", b"dst")
        with self.assertRaises(ResourceInvalid):
            fs.move.move_dir(self.fs, "foo", self.fs, "dst")
        self.assertTrue(self.fs.exists("foo/a"))
        self.assertTrue(self.fs.exists("foo/sub/b"))
        self.assertEqual(self.fs.readbytes("dst/a"), b"dst")
        self.assertEqual(self.fs.readbytes("dst/sub/b"), b"dst")
        self.assertFalse(self.fs.exists("dst/anonymous_merge"))

    def test_missing_parents(self):
        self.fs.makedirs("foo/bar")
        with self.assertRaises(ResourceNotFound):
            fs.move.move_dir(self.fs, "foo", self.fs, "missing/dst")
        with self.assertRaises(ResourceNotFound):
            fs.move.move_dir(self.fs, "missing/src", self.fs, "foo")

    def test_file_where_directory_expected(self):
        self.fs.makedirs("foo")
        self.fs.writebytes("file", b"data")
        with self.assertRaises(DirectoryExpected):
            fs.move.move_dir(self.fs, "file", self.fs, "foo")
        with self.assertRaises(DirectoryExpected):
            fs.move.move_dir(self.fs, "foo", self.fs, "file")

    def test_workers_do_not_change_behaviour(self):
        self.fs.makedirs("foo/bar")
        self.fs.writebytes("foo/bar/baz", b"data")
        self.fs.makedir("dst")
        fs.move.move_dir(self.fs, "foo", self.fs, "dst", workers=4)
        self.assertFalse(self.fs.exists("foo"))
        self.assertEqual(self.fs.readbytes("dst/bar/baz"), b"data")

    def test_preserve_time(self):
        self.fs.makedirs("foo")
        self.fs.makedir("dst")
        self.fs.writebytes("foo/file", b"data")
        timestamp = 1000000.0
        self.fs.setinfo("foo/file", {"details": {"modified": timestamp}})
        fs.move.move_dir(self.fs, "foo", self.fs, "dst", preserve_time=True)
        self.assertEqual(self.fs.getmodified("dst/file").timestamp(), timestamp)

    def test_nested_views_use_root_paths(self):
        self.fs.makedirs("outer/inner/src/deep")
        self.fs.writebytes("outer/inner/src/deep/file", b"data")
        self.fs.makedirs("outer/inner/dst")
        src_view = self.fs.opendir("outer").opendir("inner").opendir("src")
        dst_view = self.fs.opendir("outer").opendir("inner").opendir("dst")
        fs.move.move_dir(src_view, "/deep", dst_view, "/")
        self.assertFalse(self.fs.exists("outer/inner/src/deep"))
        self.assertEqual(self.fs.readbytes("outer/inner/dst/file"), b"data")

    def test_moving_root_view_into_subdirectory_is_invalid(self):
        self.fs.makedirs("foo")
        with self.assertRaises(InvalidPath):
            fs.move.move_dir(self.fs, "/", self.fs, "foo")
        with self.assertRaises(InvalidPath):
            fs.move.move_dir(self.fs, "foo", self.fs, "/")
