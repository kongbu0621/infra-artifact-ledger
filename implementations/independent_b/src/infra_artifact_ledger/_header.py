"""Read only B's fixed header in a fresh process, before SQLite recovery."""
import os
import stat
import sys


def main(path, device, inode):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (device, inode):
            return 1
        header = os.read(fd, 100)
    finally:
        os.close(fd)
    sys.stdout.buffer.write(header)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3])))
