"""Linux no-replace publication from a held file into a checked directory."""

from contextlib import contextmanager
import os


@contextmanager
def owned(resource, release):
    """Release once without letting a cleanup fault replace the primary failure."""
    try:
        yield resource
    except BaseException as primary:
        try:
            release(resource)
        except BaseException as cleanup:
            primary.add_note("Publication cleanup also failed: " + type(cleanup).__name__)
        raise
    else:
        release(resource)


@contextmanager
def link_file(fd, target, parent):
    # Use linkat with a held source and destination directory. A late rename
    # must neither supply a different inode nor redirect the link elsewhere.
    with owned(os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY), os.close) as directory:
        if not os.path.samestat(os.fstat(directory), parent):
            raise OSError("Publication directory changed.")
        os.link(f"/proc/self/fd/{fd}", target.name, dst_dir_fd=directory, follow_symlinks=True)
        yield directory
