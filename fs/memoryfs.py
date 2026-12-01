"""Manage a volatile in-memory filesystem.
"""
from __future__ import absolute_import, unicode_literals

import typing

import contextlib
import io
import os
import six
import time
from collections import OrderedDict
from threading import RLock

from . import errors
from ._typing import overload
from .base import FS
from .copy import copy_modified_time
from .enums import ResourceType, Seek
from .info import Info
from .mode import Mode
from .path import isparent, iteratepath, join, normpath, split

if typing.TYPE_CHECKING:
    from typing import (
        Any,
        BinaryIO,
        Collection,
        Dict,
        Iterable,
        Iterator,
        List,
        Optional,
        SupportsInt,
        Text,
        Tuple,
        Union,
    )

    import array
    import mmap

    from .base import _OpendirFactory
    from .info import RawInfo
    from .permissions import Permissions
    from .subfs import SubFS

    _M = typing.TypeVar("_M", bound="MemoryFS")


@six.python_2_unicode_compatible
class _MemoryFile(io.RawIOBase):
    def __init__(self, path, memory_fs, mode, dir_entry):
        # type: (Text, MemoryFS, Text, _DirEntry) -> None
        super(_MemoryFile, self).__init__()
        self._path = path
        self._memory_fs = memory_fs
        self._mode = Mode(mode)
        self._dir_entry = dir_entry

        # We are opening a file - dir_entry.bytes_file is not None
        self._bytes_io = typing.cast(io.BytesIO, dir_entry.bytes_file)

        self.accessed_time = time.time()
        self.modified_time = time.time()
        self.pos = 0

        if self._mode.truncate:
            # Acquire the quota lock before the entry lock to respect the
            # global locking order (quota lock -> entry lock).
            with self._memory_fs._quota_lock:
                with self._dir_entry.lock:
                    old_size = dir_entry.size
                    self._bytes_io.seek(0)
                    self._bytes_io.truncate()
                    # Truncating on open immediately reclaims the space.
                    self._memory_fs._release_bytes(dir_entry, old_size)
                self.pos = 0
        elif self._mode.appending:
            with self._dir_entry.lock:
                self._bytes_io.seek(0, os.SEEK_END)
                self.pos = self._bytes_io.tell()

    def __str__(self):
        # type: () -> str
        _template = "<memoryfile '{path}' '{mode}'>"
        return _template.format(path=self._path, mode=self._mode)

    @property
    def mode(self):
        # type: () -> Text
        return self._mode.to_platform_bin()

    @contextlib.contextmanager
    def _seek_lock(self):
        # type: () -> Iterator[None]
        with self._dir_entry.lock:
            self._bytes_io.seek(self.pos)
            yield
            self.pos = self._bytes_io.tell()

    def on_modify(self):  # noqa: D401
        # type: () -> None
        """Called when file data is modified."""
        self._dir_entry.modified_time = self.modified_time = time.time()

    def on_access(self):  # noqa: D401
        # type: () -> None
        """Called when file is accessed."""
        self._dir_entry.accessed_time = self.accessed_time = time.time()

    def flush(self):
        # type: () -> None
        pass

    def __iter__(self):
        # type: () -> typing.Iterator[bytes]
        self._bytes_io.seek(self.pos)
        for line in self._bytes_io:
            yield line

    def next(self):
        # type: () -> bytes
        with self._seek_lock():
            self.on_access()
            return next(self._bytes_io)

    __next__ = next

    def readline(self, size=None):
        # type: (Optional[int]) -> bytes
        if not self._mode.reading:
            raise IOError("File not open for reading")
        with self._seek_lock():
            self.on_access()
            return self._bytes_io.readline(size)

    def close(self):
        # type: () -> None
        if not self.closed:
            # Quota lock is taken before the entry lock to respect the
            # global locking order (quota lock -> entry lock).
            with self._memory_fs._quota_lock:
                with self._dir_entry.lock:
                    self._dir_entry.remove_open_file(self)
                    if (
                        not self._dir_entry._linked
                        and not self._dir_entry._open_files
                    ):
                        # The directory entry was removed while the file
                        # was open: its contents are only reclaimed when
                        # the last handle is closed.
                        self._memory_fs._release_bytes(
                            self._dir_entry, self._dir_entry.size
                        )
                    super(_MemoryFile, self).close()

    def read(self, size=None):
        # type: (Optional[int]) -> bytes
        if not self._mode.reading:
            raise IOError("File not open for reading")
        with self._seek_lock():
            self.on_access()
            return self._bytes_io.read(size)

    def readable(self):
        # type: () -> bool
        return self._mode.reading

    def readinto(self, buffer):
        # type (bytearray) -> Optional[int]
        if not self._mode.reading:
            raise IOError("File not open for reading")
        with self._seek_lock():
            self.on_access()
            return self._bytes_io.readinto(buffer)

    def readlines(self, hint=-1):
        # type: (int) -> List[bytes]
        if not self._mode.reading:
            raise IOError("File not open for reading")
        with self._seek_lock():
            self.on_access()
            return self._bytes_io.readlines(hint)

    def seekable(self):
        # type: () -> bool
        return True

    def seek(self, pos, whence=Seek.set):
        # type: (int, SupportsInt) -> int
        # NOTE(@althonos): allows passing both Seek.set and os.SEEK_SET
        with self._seek_lock():
            self.on_access()
            return self._bytes_io.seek(pos, int(whence))

    def tell(self):
        # type: () -> int
        return self.pos

    def truncate(self, size=None):
        # type: (Optional[int]) -> int
        with self._memory_fs._quota_lock:
            with self._seek_lock():
                self.on_modify()
                # Remember the logical handle position: ``_seek_lock``
                # syncs it back from the stream on exit. Reading the
                # entry size below moves the stream to the end, so every
                # later move must restore this position.
                handle_pos = self.pos
                old_size = self._dir_entry.size
                self._bytes_io.seek(handle_pos)
                new_size = self._bytes_io.truncate(size)
                if size is not None and self._bytes_io.tell() < size:
                    file_size = self._bytes_io.seek(0, os.SEEK_END)
                    self._bytes_io.write(b"\0" * (size - file_size))
                    self._bytes_io.seek(-size + file_size, os.SEEK_END)
                # ``truncate()`` without an argument returns the size at
                # the current stream position.
                new_size = new_size if size is None else size
                # Restore the stream at the handle position so the
                # truncation itself does not move it.
                self._bytes_io.seek(handle_pos)
                # Account for the size difference, including the zero
                # padding added by ``truncate``. On overflow, roll the
                # file back to its previous size and re-raise.
                if new_size > old_size:
                    try:
                        self._memory_fs._reserve_bytes(
                            self._dir_entry, new_size - old_size
                        )
                    except errors.InsufficientStorage:
                        # Roll the stream back to the exact previous
                        # contents, including any previous zero padding.
                        self._bytes_io.truncate(old_size)
                        if self._bytes_io.tell() < old_size:
                            file_size = self._bytes_io.seek(0, os.SEEK_END)
                            self._bytes_io.write(b"\0" * (old_size - file_size))
                        self._bytes_io.seek(handle_pos)
                        raise
                elif new_size < old_size:
                    # Shrinking immediately frees space.
                    self._memory_fs._release_bytes(
                        self._dir_entry, old_size - new_size
                    )
                return new_size

    def writable(self):
        # type: () -> bool
        return self._mode.writing

    def write(self, data):
        # type: (Union[bytes, memoryview, array.array[Any], mmap.mmap]) -> int
        if not self._mode.writing:
            raise IOError("File not open for writing")
        data_len = len(data)
        with self._memory_fs._quota_lock:
            with self._seek_lock():
                self.on_modify()
                # Reading the entry size seeks the underlying stream to
                # its end; remember the handle position and restore it
                # before writing.
                handle_pos = self.pos
                old_size = self._dir_entry.size
                self._bytes_io.seek(handle_pos)
                # Compute how much the write grows the file, including
                # any zero padding before the current position.
                new_size = max(old_size, handle_pos + data_len)
                # Reserve first; on failure nothing is written and the
                # handle position is left untouched.
                self._memory_fs._reserve_bytes(
                    self._dir_entry, new_size - old_size
                )
                written = self._bytes_io.write(data)
                self.pos = self._bytes_io.tell()
                return written

    def writelines(self, sequence):
        # type: (Iterable[Union[bytes, memoryview, array.array[Any], mmap.mmap]]) -> None  # noqa: E501
        for line in sequence:
            self.write(line)


class _DirEntry(object):
    def __init__(self, resource_type, name):
        # type: (ResourceType, Text) -> None
        self.resource_type = resource_type
        self.name = name
        self._dir = OrderedDict()  # type: typing.MutableMapping[Text, _DirEntry]
        self._open_files = []  # type: typing.MutableSequence[_MemoryFile]
        self._bytes_file = None  # type: Optional[io.BytesIO]
        self.lock = RLock()
        # Whether the entry is still attached to the directory tree.
        # An entry counts against the volume quota while it is linked,
        # or while it still has open file handles (or both).
        self._linked = True

        current_time = time.time()
        self.created_time = current_time
        self.accessed_time = current_time
        self.modified_time = current_time

        if not self.is_dir:
            self._bytes_file = io.BytesIO()

    @property
    def bytes_file(self):
        # type: () -> Optional[io.BytesIO]
        return self._bytes_file

    @property
    def is_dir(self):
        # type: () -> bool
        return self.resource_type == ResourceType.directory

    @property
    def size(self):
        # type: () -> int
        with self.lock:
            if self.is_dir:
                return 0
            else:
                _bytes_file = typing.cast(io.BytesIO, self._bytes_file)
                _bytes_file.seek(0, os.SEEK_END)
                return _bytes_file.tell()

    @overload
    def get_entry(self, name, default):  # noqa: F811
        # type: (Text, _DirEntry) -> _DirEntry
        pass

    @overload
    def get_entry(self, name):  # noqa: F811
        # type: (Text) -> Optional[_DirEntry]
        pass

    @overload
    def get_entry(self, name, default):  # noqa: F811
        # type: (Text, None) -> Optional[_DirEntry]
        pass

    def get_entry(self, name, default=None):  # noqa: F811
        # type: (Text, Optional[_DirEntry]) -> Optional[_DirEntry]
        assert self.is_dir, "must be a directory"
        return self._dir.get(name, default)

    def set_entry(self, name, dir_entry):
        # type: (Text, _DirEntry) -> None
        self._dir[name] = dir_entry

    def remove_entry(self, name):
        # type: (Text) -> None
        del self._dir[name]

    def clear(self):
        # type: () -> None
        self._dir.clear()

    def __contains__(self, name):
        # type: (object) -> bool
        return name in self._dir

    def __len__(self):
        # type: () -> int
        return len(self._dir)

    def list(self):
        # type: () -> List[Text]
        return list(self._dir.keys())

    def add_open_file(self, memory_file):
        # type: (_MemoryFile) -> None
        self._open_files.append(memory_file)

    def remove_open_file(self, memory_file):
        # type: (_MemoryFile) -> None
        self._open_files.remove(memory_file)

    def to_info(self, namespaces=None):
        # type: (Optional[Collection[Text]]) -> Info
        namespaces = namespaces or ()
        info = {"basic": {"name": self.name, "is_dir": self.is_dir}}
        if "details" in namespaces:
            info["details"] = {
                "_write": ["accessed", "modified"],
                "type": int(self.resource_type),
                "size": self.size,
                "accessed": self.accessed_time,
                "modified": self.modified_time,
                "created": self.created_time,
            }
        return Info(info)


@six.python_2_unicode_compatible
class MemoryFS(FS):
    """A filesystem that stored in memory.

    Memory filesystems are useful for caches, temporary data stores,
    unit testing, etc. Since all the data is in memory, they are very
    fast, but non-permanent.

    Arguments:
        max_bytes (int, optional): Maximum total number of bytes that
            file contents may occupy on the filesystem, or `None` (the
            default) for no limit. A file's contents are counted once
            as long as it has a directory entry *or* at least one open
            handle, so files removed or overwritten while still open keep
            occupying space until their last handle is closed. Directories
            do not occupy any bytes. When a write or truncate would exceed
            the quota, a `~fs.errors.InsufficientStorage` exception is
            raised and neither the file contents, the handle position nor
            the recorded usage change. Views returned by
            `~MemoryFS.opendir` and `~MemoryFS.makedir` share the quota of
            their root volume.

    Examples:
        Create with the constructor::

            >>> from fs.memoryfs import MemoryFS
            >>> mem_fs = MemoryFS()

        Or via an FS URL::

            >>> import fs
            >>> mem_fs = fs.open_fs('mem://')

        A filesystem limited to 1 KiB of file contents::

            >>> mem_fs = MemoryFS(max_bytes=1024)
            >>> mem_fs.quota_usage()
            0

    """

    _meta = {
        "case_insensitive": False,
        "invalid_path_chars": "\0",
        "network": False,
        "read_only": False,
        "thread_safe": True,
        "unicode_paths": True,
        "virtual": False,
    }  # type: Dict[Text, Union[Text, int, bool, None]]

    def __init__(self, max_bytes=None):
        # type: (Optional[int]) -> None
        """Create an in-memory filesystem.

        Arguments:
            max_bytes (int, optional): Maximum total number of bytes
                available for file contents, or `None` to disable the
                quota. Must be `None` or a non-negative integer; booleans
                and other values raise a `ValueError`.

        """
        if max_bytes is not None and (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 0
        ):
            raise ValueError("max_bytes must be None or a non-negative integer")
        super(MemoryFS, self).__init__()
        self._meta = self._meta.copy()
        self.root = self._make_dir_entry(ResourceType.directory, "")
        self._max_bytes = max_bytes
        # Total number of bytes currently charged against the quota.
        # Kept accurate regardless of whether a quota is configured, so
        # that enabling the bookkeeping never requires a tree traversal.
        self._used_bytes = 0
        # Guards ``_used_bytes`` together with the size of individual
        # entries. Locking order is always: volume lock (``self._lock``)
        # -> quota lock -> entry lock (``_DirEntry.lock``).
        self._quota_lock = RLock()

    @property
    def max_bytes(self):
        # type: () -> Optional[int]
        """Maximum number of bytes the volume may hold, or `None`."""
        return self._max_bytes

    @property
    def _quota_enabled(self):
        # type: () -> bool
        return self._max_bytes is not None

    def quota_usage(self):
        # type: () -> Optional[int]
        """Get the number of bytes currently charged against the quota.

        Returns:
            int: the total size of the live file contents (files with a
            directory entry or still referenced by open handles), or
            `None` if no quota was configured on this volume.

        """
        if not self._quota_enabled:
            return None
        with self._quota_lock:
            return self._used_bytes

    def _reserve_bytes(self, dir_entry, size, path=None):
        # type: (_DirEntry, int, Optional[Text]) -> None
        """Charge ``size`` additional bytes against the quota.

        Raises `~fs.errors.InsufficientStorage` without touching the
        recorded usage if the quota would be exceeded. Must be called
        while holding ``_quota_lock``.
        """
        if size <= 0 or not self._quota_enabled:
            return
        max_bytes = typing.cast(int, self._max_bytes)
        if self._used_bytes + size > max_bytes:
            raise errors.InsufficientStorage(
                path=path if path is not None else dir_entry.name,
                msg=(
                    "would exceed MemoryFS quota of {} bytes "
                    "(currently using {})".format(max_bytes, self._used_bytes)
                ),
            )
        self._used_bytes += size

    def _release_bytes(self, dir_entry, size):
        # type: (_DirEntry, int) -> None
        """Return ``size`` bytes to the quota. Must hold ``_quota_lock``."""
        if size <= 0 or not self._quota_enabled:
            return
        self._used_bytes -= size

    def _detach_file_entry(self, dir_entry, reclaim=True):
        # type: (_DirEntry, bool) -> None
        """Mark a removed file entry and reclaim its space if unreferenced.

        A file that still has open handles keeps being charged until the
        last one is closed; its handles continue reading and writing the
        original contents. Must be called while holding ``self._lock``.

        Set ``reclaim`` to `False` when the caller has already settled
        the quota bookkeeping for the entry (atomic publish).
        """
        if not dir_entry._linked:
            # Already detached (e.g. moved away earlier); nothing to do.
            return
        dir_entry._linked = False
        if reclaim and not dir_entry._open_files:
            # No handle keeps the contents alive, so the entry is dead and
            # its bytes are returned to the quota right away.
            with self._quota_lock:
                with dir_entry.lock:
                    self._release_bytes(dir_entry, dir_entry.size)

    def _detach_tree(self, dir_entry):
        # type: (_DirEntry) -> None
        """Detach every file entry below a directory being removed.

        Only the subtree is walked, never the whole directory tree, and
        only as part of a removal (never of a write, truncate, close or
        quota query).
        """
        for child in list(dir_entry._dir.values()):
            if child.is_dir:
                self._detach_tree(child)
            else:
                self._detach_file_entry(child)

    def _check_merge(self, src_entry, dst_entry, dst_path):
        # type: (_DirEntry, _DirEntry, Text) -> None
        """Check that ``src_entry`` can be merged into ``dst_entry``.

        No entry is modified. Raises `~fs.errors.ResourceInvalid` if a
        file is found where a directory is expected (or the other way
        around) anywhere in the tree.

        """
        for name in src_entry.list():
            src_child = typing.cast(_DirEntry, src_entry.get_entry(name))
            dst_child = dst_entry.get_entry(name)
            if dst_child is None:
                continue
            if src_child.is_dir != dst_child.is_dir:
                raise errors.ResourceInvalid(path=join(dst_path, name))
            if src_child.is_dir:
                self._check_merge(src_child, dst_child, join(dst_path, name))

    def _merge_entries(self, src_entry, dst_entry, dst_path):
        # type: (_DirEntry, _DirEntry, Text) -> None
        """Move the children of ``src_entry`` into ``dst_entry``.

        Directories with the same name are merged recursively, and files
        with the same name replace the destination entry. Entries only
        present on the destination are left untouched. ``_check_merge``
        must have been called first: this method cannot fail.

        File entries are relinked rather than copied, so their contents
        and open handles are retained and the volume usage does not
        change. A replaced destination file stops being charged when
        the move takes effect, unless it still has open handles, in
        which case it remains charged until the last one is closed.

        """
        for name in list(src_entry.list()):
            src_child = typing.cast(_DirEntry, src_entry.get_entry(name))
            dst_child = dst_entry.get_entry(name)
            if dst_child is None:
                src_entry.remove_entry(name)
                dst_entry.set_entry(name, src_child)
                src_child.name = name
            elif src_child.is_dir:
                self._merge_entries(src_child, dst_child, join(dst_path, name))
            else:
                src_entry.remove_entry(name)
                self._detach_file_entry(dst_child)
                dst_entry.set_entry(name, src_child)
                src_child.name = name

    def _move_dir_merge(self, src_path, dst_path):
        # type: (Text, Text) -> None
        """Merge the directory at ``src_path`` into ``dst_path``.

        Both paths must refer to this volume (views are resolved by the
        caller). Everything is validated before the tree is modified, so
        a failure never leaves a partial merge behind or changes the
        volume usage. The merge itself relinks existing entries instead
        of copying their contents, which makes it work even when the
        volume quota is already exhausted.

        """
        _src_path = self.validatepath(src_path)
        _dst_path = self.validatepath(dst_path)

        with self._lock:
            if _src_path == _dst_path:
                src_entry = self._get_dir_entry(_src_path)
                if src_entry is None:
                    raise errors.ResourceNotFound(src_path)
                if not src_entry.is_dir:
                    raise errors.DirectoryExpected(src_path)
                return

            if isparent(_src_path, _dst_path) or isparent(_dst_path, _src_path):
                raise errors.InvalidPath(src_path)

            src_dir, src_name = split(_src_path)
            src_parent = self._get_dir_entry(src_dir)
            if src_parent is None or not src_parent.is_dir:
                raise errors.ResourceNotFound(src_path)
            src_entry = src_parent.get_entry(src_name)
            if src_entry is None:
                raise errors.ResourceNotFound(src_path)
            if not src_entry.is_dir:
                raise errors.DirectoryExpected(src_path)

            if _dst_path == "/":
                dst_parent = self.root
                dst_name = ""
                dst_entry = self.root  # type: Optional[_DirEntry]
            else:
                dst_dir, dst_name = split(_dst_path)
                dst_parent = self._get_dir_entry(dst_dir)
                if dst_parent is None or not dst_parent.is_dir:
                    raise errors.ResourceNotFound(dst_path)
                dst_entry = dst_parent.get_entry(dst_name)

            if dst_entry is not None and not dst_entry.is_dir:
                raise errors.DirectoryExpected(dst_path)

            if dst_entry is not None:
                # Validate the whole tree before modifying anything.
                self._check_merge(src_entry, dst_entry, _dst_path)

            # Directory changes and quota bookkeeping happen together, so
            # that concurrent listings and quota queries observe the
            # merge as a single step.
            with self._quota_lock:
                if dst_entry is None:
                    dst_parent.set_entry(dst_name, src_entry)
                    src_entry.name = dst_name
                else:
                    self._merge_entries(src_entry, dst_entry, _dst_path)
                src_parent.remove_entry(src_name)

    def __repr__(self):
        # type: () -> str
        return "MemoryFS()"

    def __str__(self):
        # type: () -> str
        return "<memfs>"

    def _make_dir_entry(self, resource_type, name):
        # type: (ResourceType, Text) -> _DirEntry
        return _DirEntry(resource_type, name)

    def _get_dir_entry(self, dir_path):
        # type: (Text) -> Optional[_DirEntry]
        """Get a directory entry, or `None` if one doesn't exist."""
        with self._lock:
            dir_path = normpath(dir_path)
            current_entry = self.root  # type: Optional[_DirEntry]
            for path_component in iteratepath(dir_path):
                if current_entry is None:
                    return None
                if not current_entry.is_dir:
                    return None
                current_entry = current_entry.get_entry(path_component)
            return current_entry

    def close(self):
        # type: () -> None
        if not getattr(self, "_closed", True):
            del self.root
        return super(MemoryFS, self).close()

    def getinfo(self, path, namespaces=None):
        # type: (Text, Optional[Collection[Text]]) -> Info
        _path = self.validatepath(path)
        dir_entry = self._get_dir_entry(_path)
        if dir_entry is None:
            raise errors.ResourceNotFound(path)
        return dir_entry.to_info(namespaces=namespaces)

    def listdir(self, path):
        # type: (Text) -> List[Text]
        self.check()
        _path = self.validatepath(path)
        with self._lock:
            # locate and validate the entry corresponding to the given path
            dir_entry = self._get_dir_entry(_path)
            if dir_entry is None:
                raise errors.ResourceNotFound(path)
            if not dir_entry.is_dir:
                raise errors.DirectoryExpected(path)
            # return the filenames in the order they were created
            return dir_entry.list()

    if typing.TYPE_CHECKING:

        def opendir(self, path, factory=None):
            # type: (_M, Text, Optional[_OpendirFactory]) -> SubFS[_M]
            pass

    def makedir(
        self,  # type: _M
        path,  # type: Text
        permissions=None,  # type: Optional[Permissions]
        recreate=False,  # type: bool
    ):
        # type: (...) -> SubFS[_M]
        _path = self.validatepath(path)
        with self._lock:
            if _path == "/":
                if recreate:
                    return self.opendir(path)
                else:
                    raise errors.DirectoryExists(path)

            dir_path, dir_name = split(_path)

            parent_dir = self._get_dir_entry(dir_path)
            if parent_dir is None:
                raise errors.ResourceNotFound(path)

            dir_entry = parent_dir.get_entry(dir_name)
            if dir_entry is not None and not recreate:
                raise errors.DirectoryExists(path)

            if dir_entry is None:
                new_dir = self._make_dir_entry(ResourceType.directory, dir_name)
                parent_dir.set_entry(dir_name, new_dir)
            return self.opendir(path)

    def move(self, src_path, dst_path, overwrite=False, preserve_time=False):
        src_dir, src_name = split(self.validatepath(src_path))
        dst_dir, dst_name = split(self.validatepath(dst_path))

        with self._lock:
            src_dir_entry = self._get_dir_entry(src_dir)
            if src_dir_entry is None or src_name not in src_dir_entry:
                raise errors.ResourceNotFound(src_path)
            src_entry = src_dir_entry.get_entry(src_name)
            if src_entry.is_dir:
                raise errors.FileExpected(src_path)

            dst_dir_entry = self._get_dir_entry(dst_dir)
            if dst_dir_entry is None:
                raise errors.ResourceNotFound(dst_path)
            elif not overwrite and dst_name in dst_dir_entry:
                raise errors.DestinationExists(dst_path)

            # An overwritten destination loses its directory entry; its
            # space is reclaimed now, or when its last open handle closes.
            if dst_name in dst_dir_entry:
                old_dst_entry = dst_dir_entry.get_entry(dst_name)
                if old_dst_entry is not src_entry:
                    self._detach_file_entry(old_dst_entry)

            # move the entry from the src folder to the dst folder
            dst_dir_entry.set_entry(dst_name, src_entry)
            src_dir_entry.remove_entry(src_name)
            # make sure to update the entry name itself (see #509)
            src_entry.name = dst_name

            if preserve_time:
                copy_modified_time(self, src_path, self, dst_path)

    def movedir(self, src_path, dst_path, create=False, preserve_time=False):
        src_dir, src_name = split(self.validatepath(src_path))
        dst_dir, dst_name = split(self.validatepath(dst_path))

        with self._lock:
            src_dir_entry = self._get_dir_entry(src_dir)
            if src_dir_entry is None or src_name not in src_dir_entry:
                raise errors.ResourceNotFound(src_path)
            src_entry = src_dir_entry.get_entry(src_name)
            if not src_entry.is_dir:
                raise errors.DirectoryExpected(src_path)

            # move the entry from the src folder to the dst folder
            dst_dir_entry = self._get_dir_entry(dst_dir)
            if dst_dir_entry is None or (not create and dst_name not in dst_dir_entry):
                raise errors.ResourceNotFound(dst_path)

            # move the entry from the src folder to the dst folder
            dst_dir_entry.set_entry(dst_name, src_entry)
            src_dir_entry.remove_entry(src_name)
            # make sure to update the entry name itself (see #509)
            src_entry.name = dst_name

            if preserve_time:
                copy_modified_time(self, src_path, self, dst_path)

    def openbin(self, path, mode="r", buffering=-1, **options):
        # type: (Text, Text, int, **Any) -> BinaryIO
        _mode = Mode(mode)
        _mode.validate_bin()
        _path = self.validatepath(path)
        dir_path, file_name = split(_path)

        if not file_name:
            raise errors.FileExpected(path)

        with self._lock:
            parent_dir_entry = self._get_dir_entry(dir_path)
            if parent_dir_entry is None or not parent_dir_entry.is_dir:
                raise errors.ResourceNotFound(path)

            if _mode.create:
                if file_name not in parent_dir_entry:
                    file_dir_entry = self._make_dir_entry(ResourceType.file, file_name)
                    parent_dir_entry.set_entry(file_name, file_dir_entry)
                else:
                    file_dir_entry = self._get_dir_entry(_path)  # type: ignore
                    if _mode.exclusive:
                        raise errors.FileExists(path)

                if file_dir_entry.is_dir:
                    raise errors.FileExpected(path)

                mem_file = _MemoryFile(
                    path=_path, memory_fs=self, mode=mode, dir_entry=file_dir_entry
                )

                file_dir_entry.add_open_file(mem_file)
                return mem_file  # type: ignore

            if file_name not in parent_dir_entry:
                raise errors.ResourceNotFound(path)

            file_dir_entry = parent_dir_entry.get_entry(file_name)  # type: ignore
            if file_dir_entry.is_dir:
                raise errors.FileExpected(path)

            mem_file = _MemoryFile(
                path=_path, memory_fs=self, mode=mode, dir_entry=file_dir_entry
            )
            file_dir_entry.add_open_file(mem_file)
            return mem_file  # type: ignore

    def remove(self, path):
        # type: (Text) -> None
        _path = self.validatepath(path)

        with self._lock:
            dir_path, file_name = split(_path)
            parent_dir_entry = self._get_dir_entry(dir_path)

            if parent_dir_entry is None or file_name not in parent_dir_entry:
                raise errors.ResourceNotFound(path)

            file_dir_entry = typing.cast(_DirEntry, self._get_dir_entry(_path))
            if file_dir_entry.is_dir:
                raise errors.FileExpected(path)

            parent_dir_entry.remove_entry(file_name)
            # Keep charging the file while open handles reference it.
            self._detach_file_entry(file_dir_entry)

    def removedir(self, path):
        # type: (Text) -> None
        # make sure we are not removing root
        _path = self.validatepath(path)
        if _path == "/":
            raise errors.RemoveRootError()
        # make sure the directory is empty
        if not self.isempty(path):
            raise errors.DirectoryNotEmpty(path)
        # we can now delegate to removetree since we confirmed that
        # * path exists (isempty)
        # * path is a folder (isempty)
        # * path is not root
        self.removetree(_path)

    def removetree(self, path):
        # type: (Text) -> None
        _path = self.validatepath(path)

        with self._lock:

            if _path == "/":
                # Detach every file entry before clearing the tree so
                # that files with open handles keep occupying space.
                self._detach_tree(self.root)
                self.root.clear()
                return

            dir_path, file_name = split(_path)
            parent_dir_entry = self._get_dir_entry(dir_path)

            if parent_dir_entry is None or file_name not in parent_dir_entry:
                raise errors.ResourceNotFound(path)

            dir_dir_entry = typing.cast(_DirEntry, self._get_dir_entry(_path))
            if not dir_dir_entry.is_dir:
                raise errors.DirectoryExpected(path)

            self._detach_tree(dir_dir_entry)
            parent_dir_entry.remove_entry(file_name)

    def scandir(
        self,
        path,  # type: Text
        namespaces=None,  # type: Optional[Collection[Text]]
        page=None,  # type: Optional[Tuple[int, int]]
    ):
        # type: (...) -> Iterator[Info]
        self.check()
        _path = self.validatepath(path)
        with self._lock:
            # locate and validate the entry corresponding to the given path
            dir_entry = self._get_dir_entry(_path)
            if dir_entry is None:
                raise errors.ResourceNotFound(path)
            if not dir_entry.is_dir:
                raise errors.DirectoryExpected(path)
            # if paging was requested, slice the filenames
            filenames = dir_entry.list()
            if page is not None:
                start, end = page
                filenames = filenames[start:end]
            # yield info with the right namespaces
            for name in filenames:
                entry = typing.cast(_DirEntry, dir_entry.get_entry(name))
                yield entry.to_info(namespaces=namespaces)

    def setinfo(self, path, info):
        # type: (Text, RawInfo) -> None
        _path = self.validatepath(path)
        with self._lock:
            dir_path, file_name = split(_path)
            parent_dir_entry = self._get_dir_entry(dir_path)

            if parent_dir_entry is None or file_name not in parent_dir_entry:
                raise errors.ResourceNotFound(path)

            resource_entry = typing.cast(
                _DirEntry, parent_dir_entry.get_entry(file_name)
            )

            if "details" in info:
                details = info["details"]
                if "accessed" in details:
                    resource_entry.accessed_time = details["accessed"]  # type: ignore
                if "modified" in details:
                    resource_entry.modified_time = details["modified"]  # type: ignore

    def _publish_bytes(self, path, contents):
        # type: (Text, bytes) -> None
        """Atomically replace (or create) a file with ready-made contents.

        The complete new file is published in a single step under the
        volume lock: if it would exceed the quota, nothing is created and
        any existing destination (together with its open handles and their
        contents) is left untouched. Must be called while holding
        ``self._lock``.
        """
        _path = self.validatepath(path)
        dir_path, file_name = split(_path)

        parent_dir_entry = self._get_dir_entry(dir_path)
        if parent_dir_entry is None or not parent_dir_entry.is_dir:
            raise errors.ResourceNotFound(path)

        old_entry = parent_dir_entry.get_entry(file_name)
        if old_entry is not None and old_entry.is_dir:
            raise errors.FileExpected(path)

        new_size = len(contents)
        with self._quota_lock:
            # First, stop charging a linked destination that is not kept
            # alive by open handles: its bytes become available again.
            # Detached entries, and entries with handles, stay charged
            # until their last handle closes.
            if (
                old_entry is not None
                and old_entry._linked
                and not old_entry._open_files
            ):
                with old_entry.lock:
                    self._release_bytes(old_entry, old_entry.size)

            # Reserve the full new size up front; on failure the old entry
            # has not been touched and any released bytes are restored.
            try:
                self._reserve_bytes(
                    old_entry if old_entry is not None else parent_dir_entry,
                    new_size,
                    path=_path,
                )
            except errors.InsufficientStorage:
                if (
                    old_entry is not None
                    and old_entry._linked
                    and not old_entry._open_files
                ):
                    with old_entry.lock:
                        self._reserve_bytes(old_entry, old_entry.size, path=_path)
                raise

            new_entry = self._make_dir_entry(ResourceType.file, file_name)
            bytes_io = typing.cast(io.BytesIO, new_entry.bytes_file)
            bytes_io.write(contents)
            bytes_io.seek(0)

            if old_entry is not None:
                # Bookkeeping for a replaceable entry was settled above;
                # other entries are still charged through their handles.
                self._detach_file_entry(old_entry, reclaim=False)
            parent_dir_entry.set_entry(file_name, new_entry)

    def copy(self, src_path, dst_path, overwrite=False, preserve_time=False):
        # type: (Text, Text, bool, bool) -> None
        """Copy a file, reading the source before publishing the destination.

        When a quota is configured, the whole source is first read without
        holding the volume lock, and the new file is then published in a
        single atomic step. If reading the source fails, or if publishing
        would exceed the quota, an existing destination is left unchanged
        and a missing one is never created; handles already open on the
        destination keep seeing the previous contents.
        """
        if not self._quota_enabled:
            return super(MemoryFS, self).copy(
                src_path, dst_path, overwrite=overwrite, preserve_time=preserve_time
            )

        _src_path = self.validatepath(src_path)
        _dst_path = self.validatepath(dst_path)

        with self._lock:
            if not overwrite and self.exists(_dst_path):
                raise errors.DestinationExists(_dst_path)
            src_entry = self._get_dir_entry(_src_path)
            if src_entry is None:
                raise errors.ResourceNotFound(src_path)
            if src_entry.is_dir:
                raise errors.FileExpected(src_path)

        # Read without holding the volume lock, so the volume can still
        # answer quota queries and close handles while the read is pending.
        read_file = self.openbin(_src_path, "rb")
        try:
            contents = read_file.read()
        finally:
            read_file.close()

        with self._lock:
            if not overwrite and self.exists(_dst_path):
                raise errors.DestinationExists(_dst_path)
            self._publish_bytes(_dst_path, contents)

        if preserve_time:
            copy_modified_time(self, src_path, self, dst_path)

    def upload(self, path, file, chunk_size=None, **options):
        # type: (Text, BinaryIO, Optional[int], **Any) -> None
        """Publish the contents of a binary file object atomically.

        With a quota configured, the source is fully read first and the
        destination is then published in a single step, so a quota failure
        leaves any existing file and its open handles untouched. Without a
        quota, the regular streaming behaviour is used.
        """
        if not self._quota_enabled:
            return super(MemoryFS, self).upload(
                path, file, chunk_size=chunk_size, **options
            )

        _path = self.validatepath(path)
        # Buffer the complete source before touching the destination.
        contents = file.read()  # type: bytes
        with self._lock:
            self._publish_bytes(_path, contents)

    def writebytes(self, path, contents):
        # type: (Text, bytes) -> None
        if not isinstance(contents, bytes):
            raise TypeError("contents must be bytes")
        if not self._quota_enabled:
            return super(MemoryFS, self).writebytes(path, contents)
        _path = self.validatepath(path)
        with self._lock:
            self._publish_bytes(_path, contents)

    def writetext(
        self,
        path,  # type: Text
        contents,  # type: Text
        encoding="utf-8",  # type: Text
        errors=None,  # type: Optional[Text]
        newline="",  # type: Text
    ):
        # type: (...) -> None
        if not isinstance(contents, six.text_type):
            raise TypeError("contents must be unicode")
        if not self._quota_enabled:
            return super(MemoryFS, self).writetext(
                path,
                contents,
                encoding=encoding,
                errors=errors,
                newline=newline,
            )
        # Encode through the same text pipeline as ``FS.open``, then
        # publish the resulting bytes atomically.
        raw_buffer = io.BytesIO()
        text_file = io.TextIOWrapper(
            raw_buffer,
            encoding=encoding or "utf-8",
            errors=errors,
            newline=newline,
        )
        try:
            text_file.write(contents)
            text_file.flush()
            encoded = raw_buffer.getvalue()
        finally:
            text_file.close()
        self.writebytes(path, encoded)
