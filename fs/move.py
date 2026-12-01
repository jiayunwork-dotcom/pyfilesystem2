"""Functions for moving files between filesystems.
"""

from __future__ import print_function, unicode_literals

import typing

from ._pathcompat import commonpath
from .copy import copy_dir, copy_file
from .errors import FSError
from .memoryfs import MemoryFS
from .opener import manage_fs
from .osfs import OSFS
from .path import frombase

if typing.TYPE_CHECKING:
    from typing import Text, Union

    from .base import FS


def _resolve_root(fs, path):
    # type: (FS, Text) -> typing.Tuple[FS, Text]
    """Resolve a view returned by `~fs.base.FS.opendir` to its volume.

    Views are `~fs.subfs.SubFS` instances, which may be nested. Each
    level maps the path on to its parent filesystem, so following the
    chain translates ``path`` to the root volume that stores the data.
    Other filesystems (including other wrappers) are returned as is.

    """
    from .subfs import SubFS

    while isinstance(fs, SubFS):
        fs, path = fs.delegate_path(path)
    return fs, path


def move_fs(
    src_fs,  # type: Union[Text, FS]
    dst_fs,  # type:Union[Text, FS]
    workers=0,  # type: int
    preserve_time=False,  # type: bool
):
    # type: (...) -> None
    """Move the contents of a filesystem to another filesystem.

    Arguments:
        src_fs (FS or str): Source filesystem (instance or URL).
        dst_fs (FS or str): Destination filesystem (instance or URL).
        workers (int): Use `worker` threads to copy data, or ``0`` (default) for
            a single-threaded copy.
        preserve_time (bool): If `True`, try to preserve mtime of the
            resources (defaults to `False`).

    """
    move_dir(src_fs, "/", dst_fs, "/", workers=workers, preserve_time=preserve_time)


def move_file(
    src_fs,  # type: Union[Text, FS]
    src_path,  # type: Text
    dst_fs,  # type: Union[Text, FS]
    dst_path,  # type: Text
    preserve_time=False,  # type: bool
    cleanup_dst_on_error=True,  # type: bool
):
    # type: (...) -> None
    """Move a file from one filesystem to another.

    Arguments:
        src_fs (FS or str): Source filesystem (instance or URL).
        src_path (str): Path to a file on ``src_fs``.
        dst_fs (FS or str): Destination filesystem (instance or URL).
        dst_path (str): Path to a file on ``dst_fs``.
        preserve_time (bool): If `True`, try to preserve mtime of the
            resources (defaults to `False`).
        cleanup_dst_on_error (bool): If `True`, tries to delete the file copied to
            ``dst_fs`` if deleting the file from ``src_fs`` fails (defaults to `True`).

    """
    with manage_fs(src_fs, writeable=True) as _src_fs:
        with manage_fs(dst_fs, writeable=True, create=True) as _dst_fs:
            if _src_fs is _dst_fs:
                # Same filesystem, may be optimized
                _src_fs.move(
                    src_path, dst_path, overwrite=True, preserve_time=preserve_time
                )
                return

            if _src_fs.hassyspath(src_path) and _dst_fs.hassyspath(dst_path):
                # if both filesystems have a syspath we create a new OSFS from a
                # common parent folder and use it to move the file.
                try:
                    src_syspath = _src_fs.getsyspath(src_path)
                    dst_syspath = _dst_fs.getsyspath(dst_path)
                    common = commonpath([src_syspath, dst_syspath])
                    if common:
                        rel_src = frombase(common, src_syspath)
                        rel_dst = frombase(common, dst_syspath)
                        with _src_fs.lock(), _dst_fs.lock():
                            with OSFS(common) as base:
                                base.move(rel_src, rel_dst, preserve_time=preserve_time)
                                return  # optimization worked, exit early
                except ValueError:
                    # This is raised if we cannot find a common base folder.
                    # In this case just fall through to the standard method.
                    pass

            # Standard copy and delete
            with _src_fs.lock(), _dst_fs.lock():
                copy_file(
                    _src_fs,
                    src_path,
                    _dst_fs,
                    dst_path,
                    preserve_time=preserve_time,
                )
                try:
                    _src_fs.remove(src_path)
                except FSError as e:
                    # if the source cannot be removed we delete the copy on the
                    # destination
                    if cleanup_dst_on_error:
                        _dst_fs.remove(dst_path)
                    raise e


def move_dir(
    src_fs,  # type: Union[Text, FS]
    src_path,  # type: Text
    dst_fs,  # type: Union[Text, FS]
    dst_path,  # type: Text
    workers=0,  # type: int
    preserve_time=False,  # type: bool
):
    # type: (...) -> None
    """Move a directory from one filesystem to another.

    The source directory is merged in to the destination, and the source
    path is then removed. Items that only exist on the destination are
    left in place: directories with the same name are merged recursively,
    and files with the same name are replaced by the source file. It is
    an error for a file and a directory to share a name anywhere in the
    merged trees.

    If ``src_fs`` and ``dst_fs`` are views of the same volume (for
    instance `~fs.subfs.SubFS` objects returned by
    `~fs.base.FS.opendir`, possibly nested), the paths are resolved
    against the root volume and the directory entries are moved without
    copying their contents. This works even if the volume is full, and
    open file handles remain valid after the move.

    Arguments:
        src_fs (FS or str): Source filesystem (instance or URL).
        src_path (str): Path to a directory on ``src_fs``
        dst_fs (FS or str): Destination filesystem (instance or URL).
        dst_path (str): Path to a directory on ``dst_fs``.
        workers (int): Use ``worker`` threads to copy data, or ``0``
            (default) for a single-threaded copy. This has no effect on
            a same-volume move, which never copies file contents.
        preserve_time (bool): If `True`, try to preserve mtime of the
            resources (defaults to `False`).

    Raises:
        fs.errors.ResourceNotFound: If the source directory, or the
            parent directory of either path, does not exist.
        fs.errors.DirectoryExpected: If a file is found at ``src_path``
            or ``dst_path`` (or one of their parents is not a
            directory).
        fs.errors.InvalidPath: If either path is an ancestor of the
            other.
        fs.errors.ResourceInvalid: If a file and a directory collide
            while merging.

    Note:
        If both paths refer to the same existing directory, the move
        is a no-op. A failed move leaves the destination unchanged.

    Example:
        Merge a project directory into a backup, keeping files that only
        exist on the destination::

            import fs.move
            fs.move.move_dir('mem://', '/project', 'mem://', '/backup')

        Move the contents of one view into another view of the same
        volume; the entries are relinked, not copied::

            root_fs = fs.open_fs('mem://')
            src_view = root_fs.opendir('incoming')
            dst_view = root_fs.opendir('archive')
            fs.move.move_dir(src_view, '/', dst_view, '/')

    """
    with manage_fs(src_fs, writeable=True) as _src_fs:
        with manage_fs(dst_fs, writeable=True, create=True) as _dst_fs:
            # Resolve views to the volume that actually stores the files,
            # so that different views of the same volume are recognized.
            _src_root, _src_root_path = _resolve_root(_src_fs, src_path)
            _dst_root, _dst_root_path = _resolve_root(_dst_fs, dst_path)
            if _src_root is _dst_root and isinstance(_src_root, MemoryFS):
                # A merge can relink entries in place, avoiding any copy.
                _src_root._move_dir_merge(_src_root_path, _dst_root_path)
                return

            with _src_fs.lock(), _dst_fs.lock():
                _dst_fs.makedir(dst_path, recreate=True)
                copy_dir(
                    src_fs,
                    src_path,
                    dst_fs,
                    dst_path,
                    workers=workers,
                    preserve_time=preserve_time,
                )
                _src_fs.removetree(src_path)
