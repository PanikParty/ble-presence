#!/usr/bin/env python3
"""Prove the WAL/-shm failure and find which condition triggers it.

The hypothesis: DB is in WAL mode with no -wal/-shm files present. A reader
opening mode=ro must CREATE those siblings, which requires write+execute on
the containing directory. Under systemd's ProtectSystem=strict +
ProtectHome=read-only, /root/.ble-presence is read-only, so creation fails
with "unable to open database file".

Test each access mode separately so the failing condition is unambiguous.
"""
import os
import sqlite3
import stat
import subprocess

DB_DIR = "/root/.ble-presence"
DB = f"{DB_DIR}/ble.db"


def try_connect(label, uri):
    try:
        c = sqlite3.connect(uri, uri=True, timeout=5)
        n = c.execute("select count(*) from presence_log").fetchone()[0]
        c.close()
        print(f"  OK    {label}: {n} rows")
        return True
    except Exception as e:
        print(f"  FAIL  {label}: {type(e).__name__}: {e}")
        return False


print("=== environment ===")
print(f"  uid={os.getuid()} euid={os.geteuid()} cwd={os.getcwd()}")
st = os.stat(DB_DIR)
print(f"  dir mode: {stat.filemode(st.st_mode)}  writable={os.access(DB_DIR, os.W_OK)}")
print(f"  wal exists: {os.path.exists(DB + '-wal')}   shm exists: {os.path.exists(DB + '-shm')}")

c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
print(f"  journal_mode: {c.execute('pragma journal_mode').fetchone()[0]}")
c.close()

print("\n=== connection attempts ===")
try_connect("mode=ro", f"file:{DB}?mode=ro")
try_connect("immutable=1", f"file:{DB}?immutable=1")
try_connect("default rw", f"file:{DB}")
