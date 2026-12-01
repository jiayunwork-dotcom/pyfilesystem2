from __future__ import unicode_literals

import io
import posixpath
import threading
import unittest

import fs.copy
from fs import errors
from fs import memoryfs
from fs.test import UNICODE_TEXT, FSTestCases

try:
    # Only supported on Python 3.4+
    import tracemalloc
except ImportError:
    tracemalloc = None


class TestMemoryFS(FSTestCases, unittest.TestCase):
    """Test OSFS implementation."""

    def make_fs(self):
        return memoryfs.MemoryFS()

    def _create_many_files(self):
        for parent_dir in {"/", "/one", "/one/two", "/one/other-two/three"}:
            self.fs.makedirs(parent_dir, recreate=True)
            for file_id in range(50):
                self.fs.writetext(
                    posixpath.join(parent_dir, str(file_id)), UNICODE_TEXT
                )

    @unittest.skipUnless(
        tracemalloc, reason="`tracemalloc` isn't supported on this Python version."
    )
    def test_close_mem_free(self):
        """Ensure all file memory is freed when calling close().

        Prevents regression against issue #308.
        """
        trace_filters = [tracemalloc.Filter(True, "*/memoryfs.py")]
        tracemalloc.start()

        before = tracemalloc.take_snapshot().filter_traces(trace_filters)
        self._create_many_files()
        after_create = tracemalloc.take_snapshot().filter_traces(trace_filters)

        self.fs.close()
        after_close = tracemalloc.take_snapshot().filter_traces(trace_filters)
        tracemalloc.stop()

        [diff_create] = after_create.compare_to(
            before, key_type="filename", cumulative=True
        )
        self.assertGreater(
            diff_create.size_diff,
            0,
            "Memory usage didn't increase after creating files; diff is %0.2f KiB."
            % (diff_create.size_diff / 1024.0),
        )

        [diff_close] = after_close.compare_to(
            after_create, key_type="filename", cumulative=True
        )
        self.assertLess(
            diff_close.size_diff,
            0,
            "Memory usage increased after closing the file system; diff is %0.2f KiB."
            % (diff_close.size_diff / 1024.0),
        )

    def test_copy_preserve_time(self):
        self.fs.makedir("foo")
        self.fs.makedir("bar")
        self.fs.touch("foo/file.txt")

        src_datetime = self.fs.getmodified("foo/file.txt")

        self.fs.copy("foo/file.txt", "bar/file.txt", preserve_time=True)
        self.assertTrue(self.fs.exists("bar/file.txt"))

        dst_datetime = self.fs.getmodified("bar/file.txt")
        self.assertEqual(dst_datetime, src_datetime)


class TestMemoryFile(unittest.TestCase):
    def setUp(self):
        self.fs = memoryfs.MemoryFS()

    def tearDown(self):
        self.fs.close()

    def test_readline_writing(self):
        with self.fs.openbin("test.txt", "w") as f:
            self.assertRaises(IOError, f.readline)

    def test_readinto_writing(self):
        with self.fs.openbin("test.txt", "w") as f:
            self.assertRaises(IOError, f.readinto, bytearray(10))


class TestMemoryFSQuota(unittest.TestCase):
    """Tests for the ``max_bytes`` quota of `MemoryFS`."""

    def test_invalid_max_bytes(self):
        for invalid in (True, False, -1, -10, 1.5, "10", object()):
            with self.assertRaises(ValueError):
                memoryfs.MemoryFS(max_bytes=invalid)

    def test_valid_max_bytes(self):
        for value in (None, 0, 1, 1024):
            mem_fs = memoryfs.MemoryFS(max_bytes=value)
            self.assertEqual(mem_fs.max_bytes, value)
            mem_fs.close()

    def test_quota_disabled_by_default(self):
        mem_fs = memoryfs.MemoryFS()
        self.assertIsNone(mem_fs.max_bytes)
        self.assertIsNone(mem_fs.quota_usage())
        mem_fs.writebytes("file", b"whatever")
        self.assertIsNone(mem_fs.quota_usage())
        mem_fs.close()

    def test_basic_usage_and_exact_limit(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        self.assertEqual(mem_fs.quota_usage(), 0)
        mem_fs.writebytes("a", b"12345")
        self.assertEqual(mem_fs.quota_usage(), 5)
        # exactly reaching the limit is allowed
        mem_fs.writebytes("b", b"12345")
        self.assertEqual(mem_fs.quota_usage(), 10)
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.writebytes("c", b"x")
        # nothing was created and usage did not move on failure
        self.assertFalse(mem_fs.exists("c"))
        self.assertEqual(mem_fs.quota_usage(), 10)
        mem_fs.close()

    def test_zero_quota(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=0)
        mem_fs.touch("empty")
        self.assertEqual(mem_fs.quota_usage(), 0)
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.writebytes("file", b"a")
        self.assertFalse(mem_fs.exists("file"))
        mem_fs.close()

    def test_write_failure_is_atomic(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        with mem_fs.openbin("f", "wb") as f:
            f.write(b"hello")
            self.assertEqual(mem_fs.quota_usage(), 5)
            with self.assertRaises(errors.InsufficientStorage):
                f.write(b"world!!!")
            self.assertEqual(f.tell(), 5)
            self.assertEqual(mem_fs.readbytes("f"), b"hello")
            self.assertEqual(mem_fs.quota_usage(), 5)
            # an exact fit still works afterwards
            f.write(b"xxxxx")
            self.assertEqual(mem_fs.quota_usage(), 10)
        mem_fs.close()

    def test_seek_does_not_consume_space(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        with mem_fs.openbin("f", "wb") as f:
            f.write(b"abc")
            f.seek(8)
            self.assertEqual(mem_fs.quota_usage(), 3)
            with self.assertRaises(errors.InsufficientStorage):
                f.write(b"zzz")  # would grow to 11
            self.assertEqual(f.tell(), 8)
            self.assertEqual(mem_fs.quota_usage(), 3)
            f.write(b"z")  # grows to 9 with zero padding
        self.assertEqual(mem_fs.quota_usage(), 9)
        self.assertEqual(mem_fs.readbytes("f"), b"abc" + b"\0" * 5 + b"z")
        mem_fs.close()

    def test_truncate_accounting(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        mem_fs.writebytes("f", b"0123456789")
        with mem_fs.openbin("f", "r+b") as f:
            f.seek(4)
            self.assertEqual(f.truncate(), 4)
            self.assertEqual(f.tell(), 4)
            self.assertEqual(mem_fs.quota_usage(), 4)
            self.assertEqual(f.truncate(10), 10)
            self.assertEqual(mem_fs.quota_usage(), 10)
            self.assertEqual(mem_fs.readbytes("f"), b"0123" + b"\0" * 6)
            with self.assertRaises(errors.InsufficientStorage):
                f.truncate(11)
            self.assertEqual(mem_fs.getsize("f"), 10)
            self.assertEqual(mem_fs.quota_usage(), 10)
            self.assertEqual(f.tell(), 4)
        mem_fs.close()

    def test_open_w_truncates_and_frees_space(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        mem_fs.writebytes("f", b"0123456789")
        with mem_fs.openbin("f", "wb") as f:
            self.assertEqual(mem_fs.quota_usage(), 0)
            self.assertEqual(mem_fs.readbytes("f"), b"")
            f.write(b"ab")
            self.assertEqual(mem_fs.quota_usage(), 2)
        mem_fs.close()

    def test_remove_keeps_open_handles_charged(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.writebytes("f", b"x" * 10)
        handle = mem_fs.openbin("f", "r+b")
        mem_fs.remove("f")
        self.assertEqual(mem_fs.quota_usage(), 10)
        self.assertEqual(handle.read(), b"x" * 10)
        handle.seek(0)
        handle.write(b"y" * 50)
        self.assertEqual(mem_fs.quota_usage(), 50)
        handle.close()
        self.assertEqual(mem_fs.quota_usage(), 0)
        mem_fs.close()

    def test_recreate_path_charges_separately(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.writebytes("f", b"a" * 30)
        handle = mem_fs.openbin("f", "rb")
        mem_fs.remove("f")
        mem_fs.writebytes("f", b"b" * 20)
        self.assertEqual(mem_fs.quota_usage(), 50)
        self.assertEqual(handle.read(), b"a" * 30)
        self.assertEqual(mem_fs.readbytes("f"), b"b" * 20)
        handle.close()
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_removetree_accounting(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.makedirs("d/sub")
        mem_fs.writebytes("d/a", b"a" * 10)
        mem_fs.writebytes("d/sub/b", b"b" * 15)
        handle = mem_fs.openbin("d/a", "rb")
        mem_fs.removetree("d")
        self.assertEqual(mem_fs.quota_usage(), 10)
        handle.close()
        self.assertEqual(mem_fs.quota_usage(), 0)
        # clearing the root as well
        mem_fs.writebytes("a", b"a" * 7)
        mem_fs.removetree("/")
        self.assertEqual(mem_fs.quota_usage(), 0)
        mem_fs.close()

    def test_move_overwrite_accounting(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.writebytes("src", b"s" * 20)
        mem_fs.writebytes("dst", b"d" * 30)
        src_handle = mem_fs.openbin("src", "rb")
        dst_handle = mem_fs.openbin("dst", "rb")
        mem_fs.move("src", "dst", overwrite=True)
        # both entries stay charged while handles are open
        self.assertEqual(mem_fs.quota_usage(), 50)
        self.assertEqual(src_handle.read(), b"s" * 20)
        self.assertEqual(dst_handle.read(), b"d" * 30)
        self.assertEqual(mem_fs.readbytes("dst"), b"s" * 20)
        dst_handle.close()
        self.assertEqual(mem_fs.quota_usage(), 20)
        src_handle.close()
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_move_without_handles_reclaims_immediately(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.writebytes("src", b"s" * 20)
        mem_fs.writebytes("dst", b"d" * 30)
        mem_fs.move("src", "dst", overwrite=True)
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_move_dir_merge_does_not_consume_quota(self):
        # Moving a directory into another one relinks the entries instead
        # of copying them, so it must work even on a full volume.
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        mem_fs.makedirs("src/sub")
        mem_fs.writebytes("src/a", b"a" * 5)
        mem_fs.writebytes("src/sub/b", b"b" * 5)
        mem_fs.makedir("dst")
        self.assertEqual(mem_fs.quota_usage(), 10)

        fs.move.move_dir(mem_fs, "src", mem_fs, "dst")

        self.assertFalse(mem_fs.exists("src"))
        self.assertEqual(mem_fs.readbytes("dst/a"), b"a" * 5)
        self.assertEqual(mem_fs.readbytes("dst/sub/b"), b"b" * 5)
        self.assertEqual(mem_fs.quota_usage(), 10)
        mem_fs.close()

    def test_move_dir_merge_destination_only_left_in_place(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.makedirs("src")
        mem_fs.makedirs("dst/keep")
        mem_fs.writebytes("src/a", b"a" * 5)
        mem_fs.writebytes("dst/keep/b", b"b" * 5)

        fs.move.move_dir(mem_fs, "src", mem_fs, "dst")

        self.assertFalse(mem_fs.exists("src"))
        self.assertEqual(mem_fs.readbytes("dst/a"), b"a" * 5)
        self.assertEqual(mem_fs.readbytes("dst/keep/b"), b"b" * 5)
        self.assertEqual(mem_fs.quota_usage(), 10)
        mem_fs.close()

    def test_move_dir_merge_replaces_same_name_file(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.makedirs("src")
        mem_fs.makedirs("dst")
        mem_fs.writebytes("src/f", b"s" * 20)
        mem_fs.writebytes("dst/f", b"d" * 30)

        fs.move.move_dir(mem_fs, "src", mem_fs, "dst")

        self.assertEqual(mem_fs.readbytes("dst/f"), b"s" * 20)
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_move_dir_merge_keeps_open_handles(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.makedirs("src")
        mem_fs.makedirs("dst")
        mem_fs.writebytes("src/f", b"s" * 20)
        mem_fs.writebytes("dst/f", b"d" * 30)
        src_handle = mem_fs.openbin("src/f", "r+b")
        dst_handle = mem_fs.openbin("dst/f", "rb")

        fs.move.move_dir(mem_fs, "src", mem_fs, "dst")

        # The moved entry and the replaced destination entry are still
        # charged while their handles are open.
        self.assertEqual(mem_fs.quota_usage(), 50)
        # The source handle reads and writes the same file at its new path.
        src_handle.seek(0)
        src_handle.write(b"x" * 20)
        self.assertEqual(src_handle.read(), b"")
        src_handle.seek(0)
        self.assertEqual(src_handle.read(), b"x" * 20)
        self.assertEqual(mem_fs.readbytes("dst/f"), b"x" * 20)
        # The old destination handle keeps reading the old contents.
        self.assertEqual(dst_handle.read(), b"d" * 30)
        dst_handle.close()
        self.assertEqual(mem_fs.quota_usage(), 20)
        src_handle.close()
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_move_dir_merge_releases_closed_destination(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.makedirs("src")
        mem_fs.makedirs("dst")
        mem_fs.writebytes("src/f", b"s" * 20)
        mem_fs.writebytes("dst/f", b"d" * 30)

        fs.move.move_dir(mem_fs, "src", mem_fs, "dst")

        # Nothing keeps the replaced destination entry alive.
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_move_dir_views_share_root_quota(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        mem_fs.makedirs("outer/inner/src/sub")
        mem_fs.writebytes("outer/inner/src/sub/f", b"a" * 5)
        mem_fs.writebytes("outer/inner/src/g", b"b" * 5)
        mem_fs.makedirs("outer/inner/dst")
        self.assertEqual(mem_fs.quota_usage(), 10)

        src_view = mem_fs.opendir("outer").opendir("inner").opendir("src")
        dst_view = mem_fs.opendir("outer/inner/dst")

        fs.move.move_dir(src_view, "/", dst_view, "/")

        self.assertFalse(mem_fs.exists("outer/inner/src/sub/f"))
        self.assertEqual(mem_fs.readbytes("outer/inner/dst/sub/f"), b"a" * 5)
        self.assertEqual(mem_fs.readbytes("outer/inner/dst/g"), b"b" * 5)
        self.assertEqual(mem_fs.quota_usage(), 10)
        mem_fs.close()

    def test_views_share_root_quota(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=50)
        root_view = mem_fs.opendir("/")
        root_view.writebytes("f", b"x" * 20)
        self.assertEqual(root_view.quota_usage(), 20)
        directory = mem_fs.makedir("dir")
        directory.writebytes("g", b"y" * 10)
        self.assertEqual(mem_fs.quota_usage(), 30)
        self.assertEqual(directory.quota_usage(), 30)
        with self.assertRaises(errors.InsufficientStorage):
            directory.writebytes("h", b"z" * 30)
        # directories themselves occupy no bytes
        mem_fs.makedir("empty")
        self.assertEqual(mem_fs.quota_usage(), 30)
        mem_fs.close()

    def test_convenience_writes_are_bounded_and_atomic(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=10)
        mem_fs.writetext("t", "hello")
        self.assertEqual(mem_fs.quota_usage(), 5)
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.appendbytes("t", b"123456")
        self.assertEqual(mem_fs.readbytes("t"), b"hello")
        self.assertEqual(mem_fs.quota_usage(), 5)
        mem_fs.appendbytes("t", b"12345")
        self.assertEqual(mem_fs.quota_usage(), 10)
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.upload("u", io.BytesIO(b"x" * 11))
        self.assertFalse(mem_fs.exists("u"))
        mem_fs.close()

    def test_same_volume_copy(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=25)
        mem_fs.writebytes("src", b"a" * 10)
        mem_fs.copy("src", "dst")
        self.assertEqual(mem_fs.quota_usage(), 20)
        self.assertEqual(mem_fs.readbytes("dst"), b"a" * 10)
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.copy("src", "dst2")
        self.assertFalse(mem_fs.exists("dst2"))
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_copy_overwrite_keeps_open_target_content(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=50)
        mem_fs.writebytes("src", b"s" * 10)
        mem_fs.writebytes("dst", b"d" * 20)
        handle = mem_fs.openbin("dst", "rb")
        mem_fs.copy("src", "dst", overwrite=True)
        self.assertEqual(mem_fs.quota_usage(), 40)
        self.assertEqual(handle.read(), b"d" * 20)
        self.assertEqual(mem_fs.readbytes("dst"), b"s" * 10)
        handle.close()
        self.assertEqual(mem_fs.quota_usage(), 20)
        mem_fs.close()

    def test_copy_failure_leaves_destination_untouched(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=30)
        mem_fs.writebytes("src", b"s" * 10)
        mem_fs.writebytes("dst", b"d" * 20)
        handle = mem_fs.openbin("dst", "rb")
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.copy("src", "dst", overwrite=True)
        # old content, handle contents and usage are untouched
        self.assertEqual(mem_fs.readbytes("dst"), b"d" * 20)
        self.assertEqual(handle.read(), b"d" * 20)
        self.assertEqual(mem_fs.quota_usage(), 30)
        handle.close()
        mem_fs.close()

    def test_writebytes_failure_restores_released_bytes(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=5)
        mem_fs.writebytes("keep", b"abc")
        with self.assertRaises(errors.InsufficientStorage):
            mem_fs.writebytes("keep", b"z" * 6)
        self.assertEqual(mem_fs.readbytes("keep"), b"abc")
        self.assertEqual(mem_fs.quota_usage(), 3)
        mem_fs.close()

    def test_cross_volume_copy_file(self):
        src_fs = memoryfs.MemoryFS()
        src_fs.writebytes("s", b"q" * 6)
        dst_fs = memoryfs.MemoryFS(max_bytes=5)
        with self.assertRaises(errors.InsufficientStorage):
            fs.copy.copy_file(src_fs, "s", dst_fs, "d")
        self.assertFalse(dst_fs.exists("d"))
        other_dst = memoryfs.MemoryFS(max_bytes=6)
        fs.copy.copy_file(src_fs, "s", other_dst, "d")
        self.assertEqual(other_dst.quota_usage(), 6)
        self.assertEqual(other_dst.readbytes("d"), b"q" * 6)
        src_fs.close()
        dst_fs.close()
        other_dst.close()

    def test_dst_responsive_while_source_is_read(self):
        class SlowSource(io.BytesIO):
            def __init__(self, data, dst_fs):
                super(SlowSource, self).__init__(data)
                self.dst_fs = dst_fs

            def read(self, *args, **kwargs):
                # the destination volume must remain usable while the
                # source is being read
                self.dst_fs.quota_usage()
                return super(SlowSource, self).read(*args, **kwargs)

        dst_fs = memoryfs.MemoryFS(max_bytes=100)
        dst_fs.upload("f", SlowSource(b"abc", dst_fs))
        self.assertEqual(dst_fs.quota_usage(), 3)
        dst_fs.close()

    def test_source_read_failure_leaves_destination(self):
        class FailingSource(io.BytesIO):
            def read(self, *args, **kwargs):
                raise RuntimeError("boom")

        mem_fs = memoryfs.MemoryFS(max_bytes=100)
        mem_fs.writebytes("dst", b"keep")
        with self.assertRaises(RuntimeError):
            mem_fs.upload("dst", FailingSource(b"data"))
        self.assertEqual(mem_fs.readbytes("dst"), b"keep")
        self.assertEqual(mem_fs.quota_usage(), 4)
        mem_fs.close()

    def test_concurrent_close_of_detached_entry(self):
        mem_fs = memoryfs.MemoryFS(max_bytes=1000)
        mem_fs.writebytes("f", b"a" * 100)
        handles = [mem_fs.openbin("f", "rb") for _ in range(20)]
        mem_fs.remove("f")
        self.assertEqual(mem_fs.quota_usage(), 100)

        errors = []

        def close_handle(handle):
            try:
                handle.close()
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=close_handle, args=(handle,))
            for handle in handles
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        # the bytes are released exactly once, when the last handle closes
        self.assertEqual(mem_fs.quota_usage(), 0)
        mem_fs.close()
