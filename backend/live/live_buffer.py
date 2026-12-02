"""Private, byte-bounded compressed live history. No network or video in-memory archive."""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, Field


class StorageFull(ValueError):
    pass


class LiveLimits(BaseModel):
    model_config = {'extra': 'forbid', 'strict': True}
    buffer_bytes: int = Field(default=512_000_000, ge=1_000_000, le=4_000_000_000)
    saved_bytes: int = Field(default=1_000_000_000, ge=1_000_000, le=20_000_000_000)
    scratch_bytes: int = Field(default=1_000_000_000, ge=1_000_000, le=10_000_000_000)
    reserve_bytes: int = Field(default=2_000_000_000, ge=2_000_000_000, le=20_000_000_000)
    history_seconds: int = Field(default=120, ge=90, le=120)
    chunk_seconds: int = Field(default=5, ge=5, le=10)
    pre_seconds: int = Field(default=25, ge=20, le=30)
    post_seconds: int = Field(default=30, ge=20, le=40)
    latency_seconds: float = Field(default=0.0, ge=-60, le=60)
    duration_seconds: int = Field(default=21600, ge=60, le=21600)
    wait_offline_seconds: int = Field(default=0, ge=0, le=1800)


def private_json(path: Path, value):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError('Unsafe live manifest path')
    fd, temp = tempfile.mkstemp(prefix='.manifest-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(value, file, ensure_ascii=False, allow_nan=False)
            file.flush(); os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp): os.unlink(temp)


def file_bytes(folder: Path):
    total = 0
    if folder.is_symlink(): raise ValueError('Live storage cannot contain symlinks')
    if not folder.exists(): return 0
    for path in folder.rglob('*'):
        if path.is_symlink(): raise ValueError('Live storage cannot contain symlinks')
        if path.is_file(): total += path.stat().st_size
    return total


class LiveStorage:
    """Ceilings are checked before writes; no disk preallocation and no saved-media eviction."""
    def __init__(self, root, generated, limits: LiveLimits, *, output_root=None):
        self.root, self.generated = Path(root).absolute(), Path(generated).absolute()
        self.output_root = Path(output_root).absolute() if output_root is not None else None
        self.limits, self.lock = limits, threading.RLock()
        self.peak_bytes = {'buffer': 0, 'scratch': 0, 'saved': 0}
        self.reserved = {'buffer': 0, 'scratch': 0, 'saved': 0}
        for parent in (self.root, *self.root.parents):
            if parent.is_symlink(): raise ValueError('Unsafe live storage root')
        marker = self.root / '.owner'
        if self.root.exists() and any(self.root.iterdir()) and (not marker.is_file() or marker.is_symlink() or marker.read_text() != 'OpenShorts live v1'):
            raise ValueError('Live storage directory is not owned by OpenShorts')
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not marker.exists():
            fd=os.open(marker, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
            with os.fdopen(fd,'w') as f:f.write('OpenShorts live v1')
        for name in ('buffer', 'scratch', 'highlights'):
            path=self.root/name
            if path.is_symlink(): raise ValueError('Unsafe live directory')
            path.mkdir(mode=0o700, exist_ok=True)
        self.registry_path = self.root/'packs.json'
        self.packs = self.read_json(self.registry_path, {})
        if not isinstance(self.packs,dict) or len(self.packs)>1000:raise ValueError('Invalid live pack registry')
        for job, folder in self.packs.items():
            UUID(job)
            self.pack_folder(folder)

    def pack_folder(self, entry):
        root, name = self.generated, entry
        if isinstance(entry, dict):
            if set(entry) != {'location', 'folder'} or entry['location'] != 'output' or self.output_root is None:
                raise ValueError('Unsafe live pack registry')
            root, name = self.output_root, entry['folder']
        if not isinstance(name, str) or not name or Path(name).name != name or name in ('.', '..'):
            raise ValueError('Unsafe live pack registry')
        folder = root / name
        if any(path.is_symlink() for path in (folder, *folder.parents)):
            raise ValueError('Unsafe live publishing folder')
        return folder

    @staticmethod
    def read_json(path, default):
        if path.is_symlink(): raise ValueError('Unsafe live manifest')
        if path.exists() and path.stat().st_size > 2_000_000:
            raise ValueError('Live manifest exceeds the safe size limit')
        return json.loads(path.read_text()) if path.exists() else default

    def register_pack(self, job, folder):
        UUID(job);folder=Path(folder)
        parent = folder.absolute().parent
        if parent == self.generated:
            entry = folder.name
        elif self.output_root is not None and parent == self.output_root:
            entry = {'location': 'output', 'folder': folder.name}
        else:
            raise ValueError('Unsafe live publishing folder')
        self.pack_folder(entry)
        with self.lock:
            if job not in self.packs and len(self.packs)>=1000:raise StorageFull('Live highlight count limit reached; existing clips retained.')
            self.packs[job]=entry
            private_json(self.registry_path,self.packs)

    def usage(self, area):
        if area=='saved':
            if self.generated.is_symlink():raise ValueError('Unsafe publishing root')
            total = file_bytes(self.root/'highlights')
            for job, entry in self.packs.items():
                total += file_bytes(self.pack_folder(entry))
                if isinstance(entry, dict):
                    index = self.generated / '.locations' / f'{job}.json'
                    if index.is_symlink() or index.parent.is_symlink():
                        raise ValueError('Unsafe live output folder index')
                    if index.is_file(): total += index.stat().st_size
            return total
        if area not in ('buffer','scratch'):raise ValueError('Unknown live storage area')
        return file_bytes(self.root/area)

    def check(self, area, incoming=0):
        ceiling=getattr(self.limits, {'buffer':'buffer_bytes','scratch':'scratch_bytes','saved':'saved_bytes'}[area])
        if incoming<0 or self.usage(area)+self.reserved[area]+incoming>ceiling:
            raise StorageFull(f'{area.title()} storage ceiling reached. This write was refused; saved highlights retained. Change limits explicitly before restarting.')
        if shutil.disk_usage(self.root).free < self.limits.reserve_bytes+incoming+sum(self.reserved.values()):
            raise StorageFull('Less than the required free-disk reserve remains. This operation stopped safely; saved highlights retained. Free disk space before restarting.')

    @contextlib.contextmanager
    def reservation(self, area, amount):
        with self.lock:
            self.check(area, amount)
            self.reserved[area] += amount
        try:
            yield
        finally:
            with self.lock:
                self.reserved[area] -= amount

    def snapshot(self):
        with self.lock:
            return {**{a+'_bytes':self.usage(a) for a in ('buffer','scratch','saved')},
                    'free_bytes':shutil.disk_usage(self.root).free,'limits':self.limits.model_dump()}

    def writer(self, path, area):return BudgetWriter(self,Path(path),area)

    def recover_temporary(self):
        """Caller holds active.lock. Children inherit that lock, including after parent failure."""
        with self.lock:
            for area in ('buffer','scratch'):
                folder=self.root/area
                file_bytes(folder)  # Fail closed on symlinks before deleting anything.
                paths=sorted(folder.rglob('*'), key=lambda p:len(p.parts),reverse=True)
                for path in paths:
                    if path.is_file():
                        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
                        try:
                            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                            path.unlink()
                        except BlockingIOError:pass
                        finally:os.close(fd)
                    elif path.is_dir():
                        try:path.rmdir()
                        except OSError:pass


class BudgetWriter:
    def __init__(self, storage, path, area):
        self.storage,self.path,self.area=storage,path,area
        parent=storage.root/({'saved':'highlights'}.get(area,area))
        owned=path.absolute().is_relative_to(parent)
        if area=='saved' and path.absolute().parent in {storage.pack_folder(entry) for entry in storage.packs.values()}:
            owned=True # Registered live-pack archival files count in the same saved ceiling.
        if not owned or any(p.is_symlink() for p in (path,*path.parents)):
            raise ValueError('Unsafe live output path')
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        fcntl.flock(self.fd,fcntl.LOCK_EX|fcntl.LOCK_NB)

    def write(self,data):
        with self.storage.lock:
            self.storage.check(self.area,len(data))
            view=memoryview(data)
            while view:
                written=os.write(self.fd,view)
                view=view[written:]
            self.storage.peak_bytes[self.area]=max(self.storage.peak_bytes[self.area], self.storage.usage(self.area))

    def close(self):
        if self.fd is not None:
            fd,self.fd=self.fd,None
            try:os.fsync(fd)
            finally:os.close(fd)
    def __enter__(self):return self
    def __exit__(self,*args):self.close()


def video_pts(packet):
    """Read a video PES PTS from a 188-byte MPEG-TS packet; no video decode or frame retention."""
    if len(packet)!=188 or packet[0]!=0x47 or not packet[1]&0x40:return None
    control=(packet[3]>>4)&3
    if not control&1:return None
    offset=4+(1+packet[4] if control&2 else 0)
    if offset+14>188 or packet[offset:offset+3]!=b'\0\0\1' or not 0xe0<=packet[offset+3]<=0xef:return None
    if not packet[offset+7]&0x80:return None
    p=packet[offset+9:offset+14]
    value=((p[0]&14)<<29)|(p[1]<<22)|((p[2]&254)<<14)|(p[3]<<7)|(p[4]>>1)
    return value/90000


@dataclass
class Chunk:
    path: Path
    start: float
    end: float
    epoch: int


class RollingBuffer:
    def __init__(self, storage, session):
        UUID(session)
        self.storage=storage;self.folder=storage.root/'buffer'/session
        if self.folder.exists():raise ValueError('Live buffer already exists; recover before reuse')
        self.folder.mkdir(mode=0o700)
        self.lock=threading.RLock();self.chunks=[];self.writer=None
        self.tail=b'';self.first_pts=None;self.last_pts=None;self.latest=0.0
        self.sequence=0;self.epoch=0;self.epoch_base=0.;self.chunk_start=0.;self.wrap=0.

    def new_epoch(self):
        self.finish()
        with self.lock:
            self.epoch+=1;self.epoch_base=self.latest+1.;self.first_pts=None;self.last_pts=None;self.wrap=0.

    def _open(self,start):
        self.sequence+=1;self.chunk_start=start
        path=self.folder/f'{self.sequence:08d}-{self.epoch}.ts'
        self.writer=self.storage.writer(path,'buffer')

    def _close(self):
        if self.writer:
            path=self.writer.path;self.writer.close();self.writer=None
            if path.stat().st_size:self.chunks.append(Chunk(path,self.chunk_start,self.latest,self.epoch))
            else:path.unlink()

    def feed(self,data):
        if len(data)>262144:raise ValueError('Live pipe reads must stay bounded')
        with self.lock:
            data=self.tail+data;length=(len(data)//188)*188;self.tail=data[length:]
            block=0
            for offset in range(0,length,188):
                packet=data[offset:offset+188]
                if packet[0]!=0x47:raise ValueError('Capture did not produce aligned MPEG-TS packets')
                pts=video_pts(packet)
                if pts is not None:
                    if self.last_pts is not None and self.last_pts-pts>40000:self.wrap+=(1<<33)/90000
                    if self.first_pts is None:self.first_pts=pts
                    seconds=pts+self.wrap-self.first_pts+self.epoch_base
                    if self.last_pts is not None and seconds>self.latest+30:raise ValueError('Stream timestamp discontinuity; restart monitoring to recalibrate latency')
                    if self.last_pts is not None and seconds < self.latest-2:
                        raise ValueError('Stream timestamp moved backwards; restart monitoring to recalibrate latency')
                    self.last_pts=pts;self.latest=max(self.latest,seconds)
                    # A time-only cut can discard SPS/PPS until the next keyframe, making
                    # an unchanged long-GOP feed look like an unknown/mixed format.
                    random_access = (packet[3] >> 4) & 2 and packet[4] >= 1 and packet[5] & 0x40
                    if self.writer and random_access and seconds-self.chunk_start>=self.storage.limits.chunk_seconds:
                        self.writer.write(data[block:offset]);block=offset
                        self._close();self.trim();self._open(seconds)
                if self.writer is None:self._open(self.latest)
            if length>block:self.writer.write(data[block:length])

    def finish(self):
        with self.lock:
            self._close();self.tail=b'';self.trim()

    def trim(self):
        with self.lock, self.storage.lock:
            kept=[]
            for chunk in self.chunks:
                if chunk.end>=self.latest-self.storage.limits.history_seconds:
                    kept.append(chunk);continue
                fd=os.open(chunk.path,os.O_RDONLY|os.O_NOFOLLOW)
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);chunk.path.unlink()
                except BlockingIOError:kept.append(chunk)
                finally:os.close(fd)
            self.chunks=kept

    @contextlib.contextmanager
    def lease(self,start,end):
        fds=[]
        try:
            with self.lock:
                chunks=[c for c in self.chunks if c.end>=start and c.start<=end]
                if not chunks or chunks[-1].end+0.2<end:raise ValueError('Required post-spike footage has not closed yet')
                if chunks[0].start>start+0.2:
                    raise ValueError('Required pre-spike footage expired before extraction. No shorter substitute was saved.')
                if len({c.epoch for c in chunks})!=1:raise ValueError('Highlight crosses a recording interruption; no unsynchronized clip was saved')
                for chunk in chunks:
                    fd=os.open(chunk.path,os.O_RDONLY|os.O_NOFOLLOW)
                    fcntl.flock(fd,fcntl.LOCK_SH|fcntl.LOCK_NB);fds.append(fd)
                lease=type('ChunkLease',(),{'paths':[c.path for c in chunks],'fds':tuple(fds),
                    'start':chunks[0].start,'end':chunks[-1].end,'requested_start':max(start,chunks[0].start)})()
            yield lease
        finally:
            for fd in fds:os.close(fd)
            self.trim()
