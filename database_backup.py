"""Consistent private SQLite snapshots; restore only to a NEW path, never over a live ledger."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3


def copy_database(source, destination):
    source=Path(source).absolute(); destination=Path(destination).absolute()
    if source.is_symlink() or any(p.is_symlink() for p in source.parents):
        raise ValueError('Database source must not use symlinks')
    if not source.is_file():raise FileNotFoundError(source)
    if any(p.is_symlink() for p in destination.parents):raise ValueError('Unsafe backup directory')
    destination.parent.mkdir(parents=True,exist_ok=True)
    fd=os.open(destination,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=30)) as original:
            with closing(sqlite3.connect(destination,timeout=30)) as target:
                original.backup(target)
                if target.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
                    raise sqlite3.DatabaseError('Backup integrity check failed')
        with destination.open('rb') as stream:
            os.fsync(stream.fileno())
            checksum=hashlib.file_digest(stream,'sha256').hexdigest()
        directory=os.open(destination.parent,os.O_RDONLY)
        try:os.fsync(directory)
        finally:os.close(directory)
        return {'bytes':destination.stat().st_size,'sha256':checksum,
                'integrity_check':'ok','overwritten':False}
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source',type=Path);parser.add_argument('destination',type=Path)
    args=parser.parse_args()
    print(json.dumps(copy_database(args.source,args.destination),indent=2))
