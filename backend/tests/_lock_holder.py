"""Lock-holder child process for InstanceLock regression tests.

Acquires an exclusive lock on the given path, prints "locked", then
holds it (mode=hold: until killed) or releases it (mode=release: exits 0).

Mirrors Rust InstanceLock semantics:
  - Opens WITHOUT truncating (the lock file is persistent).
  - Locks byte 0 explicitly on Windows (msvcrt is position-based).
  - Never deletes the file on exit.
"""
import os
import sys
import time

path, mode = sys.argv[1], sys.argv[2]

# Create the file if missing, without truncating if it exists.
if not os.path.exists(path):
    open(path, "w").close()
f = open(path, "r+")

if sys.platform == "win32":
    import msvcrt
    # Ensure at least one byte exists (msvcrt locks a byte range).
    if os.path.getsize(path) == 0:
        f.write("0")
        f.flush()
    # Seek to byte 0: parent and child always contend for the same region.
    f.seek(0)
    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)  # lock 1 byte at pos 0
else:
    import fcntl
    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

print("locked", flush=True)

if mode == "hold":
    while True:
        time.sleep(0.5)
elif mode == "release":
    time.sleep(0.5)
    sys.exit(0)  # process exit closes the handle; OS releases; file stays
