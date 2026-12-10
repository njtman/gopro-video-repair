"""Loopback-only browser and recovery API foundation; not a public server."""
from __future__ import annotations

import argparse
import codecs
from dataclasses import dataclass
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

ROOT = Path(__file__).resolve().parents[2]
from gopro_video_repair import worker as recovery_worker
from gopro_video_repair import reporting as sentry_reporting
from gopro_video_repair.application import application_metadata, worker_environment
from gopro_video_repair.usage import CONSENT_VERSION, duration_bucket, permitted
UI_ROOT = ROOT / 'apps' / 'ui'
# Request paths select fixed application assets; they are never joined to a
# filesystem path or decoded into one. Uploaded files live in a separate store.
UI_ASSETS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/index.html': ('index.html', 'text/html; charset=utf-8'),
    '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
    '/project-links.mjs': ('project-links.mjs', 'text/javascript; charset=utf-8'),
    '/project-links.json': ('project-links.json', 'application/json'),
    '/acknowledgments.mjs': ('acknowledgments.mjs', 'text/javascript; charset=utf-8'),
    '/app.css': ('app.css', 'text/css; charset=utf-8'),
    '/brand-damaged.png': ('brand-damaged.png', 'image/png'),
    '/brand-repaired.png': ('brand-repaired.png', 'image/png'),
    '/adapter.mjs': ('adapter.mjs', 'text/javascript; charset=utf-8'),
    '/local-adapter.js': ('local-adapter.js', 'text/javascript; charset=utf-8'),
    '/web-adapter.mjs': ('web-adapter.mjs', 'text/javascript; charset=utf-8'),
    '/diagnostics.mjs': ('diagnostics.mjs', 'text/javascript; charset=utf-8'),
    '/drop-targets.mjs': ('drop-targets.mjs', 'text/javascript; charset=utf-8'),
    '/workspace.mjs': ('workspace.mjs', 'text/javascript; charset=utf-8'),
    '/legacy-workspace.mjs': ('legacy-workspace.mjs', 'text/javascript; charset=utf-8'),
    '/workspace-model.mjs': ('workspace-model.mjs', 'text/javascript; charset=utf-8'),
    '/batch-web.mjs': ('batch-web.mjs', 'text/javascript; charset=utf-8'),
    '/appearance.js': ('appearance.js', 'text/javascript; charset=utf-8'),
    '/recovery-progress.mjs': ('recovery-progress.mjs', 'text/javascript; charset=utf-8'),
    '/recovery-messages.mjs': ('recovery-messages.mjs', 'text/javascript; charset=utf-8'),
    '/upload-progress.mjs': ('upload-progress.mjs', 'text/javascript; charset=utf-8'),
    '/usage-ui.mjs': ('usage-ui.mjs', 'text/javascript; charset=utf-8'),
    '/i18n.mjs': ('i18n.mjs', 'text/javascript; charset=utf-8'),
    '/locales/en.mjs': ('locales/en.mjs', 'text/javascript; charset=utf-8'),
    '/locales/fr.mjs': ('locales/fr.mjs', 'text/javascript; charset=utf-8'),
    '/locales/es.mjs': ('locales/es.mjs', 'text/javascript; charset=utf-8'),
    '/locales/de.mjs': ('locales/de.mjs', 'text/javascript; charset=utf-8'),
    '/sentry-frontend.mjs': ('sentry-frontend.mjs', 'text/javascript; charset=utf-8'),
    '/sentry-sdk.js': ('sentry-sdk.js', 'text/javascript; charset=utf-8'),
}
IDENTIFIER = re.compile(r'[0-9a-f]{32}\Z')
TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted'}
WORKER_STAGES = ('reading_reference', 'recovering_video', 'recovering_audio',
                 'checking_video', 'wrapping_video', 'muxing_output', 'validating_output')


class APIError(Exception):
    def __init__(self, status, message, allow=None):
        self.status, self.message = status, message
        self.allow = allow


@dataclass
class Config:
    directory: Path
    ffmpeg: str
    ffprobe: str
    worker: Path = Path(recovery_worker.__file__)
    max_upload: int = 20 * 1024**3
    max_storage: int = 50 * 1024**3
    max_uploads: int = 128
    max_jobs: int = 128
    max_events: int = 256
    max_event_bytes: int = 65536


class RecoveryService:
    def __init__(self, config):
        self.config = config
        self.root = config.directory.expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.stat().st_mode & 0o077:
            raise ValueError('Use a private data directory (permissions 0700).')
        self.lockfile = (self.root / 'service.lock').open('a+b')
        try:
            fcntl.flock(self.lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lockfile.close()
            raise ValueError('Another service is using this data directory.') from None
        for name in ('uploads', 'jobs'):
            (self.root / name).mkdir(mode=0o700, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.root / 'state.sqlite3', check_same_thread=False)
        os.chmod(self.root / 'state.sqlite3', 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS uploads (
                id TEXT PRIMARY KEY, role TEXT, name TEXT, size INTEGER);
            CREATE TABLE IF NOT EXISTS upload_discards (
                id TEXT PRIMARY KEY, role TEXT, size INTEGER);
            CREATE TABLE IF NOT EXISTS recovery_discards (
                kind TEXT, id TEXT, pending INTEGER, created REAL,
                PRIMARY KEY(kind,id));
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, request_key TEXT UNIQUE, reference_id TEXT,
                damaged_id TEXT, lrv_id TEXT, status TEXT, created REAL,
                updated REAL, stage TEXT, result TEXT, error TEXT,
                next_sequence INTEGER DEFAULT 1);
            CREATE TABLE IF NOT EXISTS events (
                job_id TEXT, sequence INTEGER, payload TEXT,
                PRIMARY KEY(job_id, sequence));
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY, request_key TEXT UNIQUE, inputs TEXT,
                status TEXT, created REAL, updated REAL);
            CREATE TABLE IF NOT EXISTS batch_clips (
                batch_id TEXT, position INTEGER, client_id TEXT, job_id TEXT UNIQUE,
                PRIMARY KEY(batch_id, position));
        ''')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(jobs)')}
        if 'usage_started' not in columns:
            self.db.execute('ALTER TABLE jobs ADD COLUMN usage_started REAL')
        self.active = None
        self.closed = False
        self.storage_faults = {}
        self.reserved = 0
        self.pending_uploads = 0
        row = self.db.execute("SELECT value FROM settings WHERE key='sentry_opt_in'").fetchone()
        self.reporting_enabled = bool(row and row['value'] == '1' and self.reporting_configured())
        usage = self.db.execute("SELECT value FROM settings WHERE key='usage_opt_in'").fetchone()
        decided = self.db.execute("SELECT value FROM settings WHERE key='consent_decided'").fetchone()
        version = self.db.execute("SELECT value FROM settings WHERE key='consent_version'").fetchone()
        self.consent_version = int(version['value']) if version and version['value'].isdigit() else 0
        self.usage_enabled = bool(usage and usage['value'] == '1' and self.backend_reporting_configured()
                                  and self.consent_version >= CONSENT_VERSION)
        self.consent_decided = bool(row or usage or decided and decided['value'] == '1')
        self.usage_window = time.monotonic()
        self.usage_requests = 0
        self._configure_reporting()
        for row in self.db.execute("SELECT id FROM jobs WHERE status NOT IN ('completed','failed','cancelled','interrupted')").fetchall():
            self._finish(row['id'], 'interrupted', {'code': 'server_restart',
                         'message': 'The service stopped before the job settled. Submit a new job.'})
        self.db.execute("UPDATE batches SET status='interrupted',updated=? WHERE status IN ('running','stopping')", (time.time(),))
        self.db.commit()
        try:
            pending = self.db.execute('SELECT kind,id FROM recovery_discards WHERE pending=1').fetchall()
            uploads = [row['id'] for row in self.db.execute('SELECT id FROM upload_discards')]
            if pending or uploads:
                self.discard_recoveries({'batch_ids': [row['id'] for row in pending if row['kind']=='batches'],
                                         'job_ids': [row['id'] for row in pending if row['kind']=='jobs'],
                                         'upload_ids': uploads}, _resume=True)
            self._cleanup_terminal_working_dirs()
        except (APIError, OSError, sqlite3.Error):
            # Intent remains durable and can be retried through explicit cleanup.
            # A cleanup failure must not erase an otherwise validated result.
            pass

    def _row(self, table, identifier):
        if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
            raise APIError(404, 'Unknown identifier.')
        if table in ('jobs', 'batches') and self.db.execute(
                'SELECT 1 FROM recovery_discards WHERE kind=? AND id=?', (table, identifier)).fetchone():
            raise APIError(410, 'This recovery was cleared from server storage. Start a new recovery to continue.')
        row = self.db.execute(f'SELECT * FROM {table} WHERE id=?', (identifier,)).fetchone()
        if row is None:
            raise APIError(404, 'Unknown identifier.')
        return row

    def _append_event(self, job_id, event):
        """Append inside the caller's transaction; never publish a partial state."""
        row = self._row('jobs', job_id)
        event = {'version': 1, 'job_id': job_id, **event, 'sequence': row['next_sequence']}
        payload = json.dumps(event)
        self.db.execute('INSERT INTO events VALUES (?,?,?)', (job_id, event['sequence'], payload))
        self.db.execute('UPDATE jobs SET next_sequence=next_sequence+1,updated=? WHERE id=?',
                        (time.time(), job_id))
        # Bound both rows and retained JSON bytes, even for huge stderr streams.
        rows = self.db.execute('SELECT sequence,length(CAST(payload AS BLOB)) AS size FROM events WHERE job_id=? ORDER BY sequence DESC', (job_id,)).fetchall()
        size = 0
        for index, item in enumerate(rows):
            size += item['size']
            if index >= self.config.max_events or size > self.config.max_event_bytes:
                self.db.execute('DELETE FROM events WHERE job_id=? AND sequence<=?',
                                (job_id, item['sequence']))
                break

    def _event(self, job_id, event):
        with self.db:
            self._append_event(job_id, event)

    def _finish(self, job_id, status, error=None, result=None):
        previous = self._row('jobs', job_id)
        if previous['status'] in TERMINAL:
            return
        fields = {'event': status}
        if error:
            fields.update(error)
        if result:
            fields['result'] = result
        # Result metadata and both final events form one durability boundary.
        # If either event or COMMIT fails, rollback leaves an unfinished job;
        # _run can remove its unpublished file without retaining false success.
        with self.db:
            self.db.execute('UPDATE jobs SET status=?,error=?,result=?,updated=? WHERE id=?',
                            (status, json.dumps(error) if error else None,
                             json.dumps(result) if result else None, time.time(), job_id))
            self._append_event(job_id, fields)
            self._append_event(job_id, {'event': 'settled', 'status': status})
        # Only committed, host-validated outcomes count. No UI or worker event
        # directly increments the repaired counter; polling and retries cannot replay it.
        if previous['usage_started'] is not None and self.usage_enabled:
            attributes = self._usage_job_attributes(previous)
            stage = json.loads(previous['stage']) if previous['stage'] else {}
            attributes.update(outcome=status, stage=str(stage.get('index', 'preparing')),
                              duration_bucket=duration_bucket(max(0, time.time() - previous['usage_started'])))
            sentry_reporting.capture_usage('gopro.recovery', attributes)
            if status == 'completed':
                sentry_reporting.capture_usage('gopro.videos.repaired',
                    {key: attributes[key] for key in ('mode', 'telemetry')})

    def _usage_job_attributes(self, row):
        count = self.db.execute('SELECT count(*) FROM batch_clips WHERE batch_id = '
            '(SELECT batch_id FROM batch_clips WHERE job_id=?)', (row['id'],)).fetchone()[0]
        return {'mode': 'batch' if count > 1 else 'single', 'telemetry': bool(row['lrv_id'])}

    def _upload_path(self, row):
        return self.root / 'uploads' / (row['id'] + ('.LRV' if row['role'] == 'lrv' else '.MP4'))

    def _storage_used(self):
        total = 0
        for directory, _, files in os.walk(self.root, followlinks=False):
            for name in files:
                try:
                    metadata = (Path(directory) / name).lstat()
                    if stat.S_ISREG(metadata.st_mode):
                        total += metadata.st_size
                except FileNotFoundError:
                    # A worker can remove an intermediate during traversal.
                    continue
        return total

    def _unused_upload_rows(self):
        return self.db.execute('''SELECT id,role,size FROM uploads u
            WHERE NOT EXISTS (SELECT 1 FROM jobs j WHERE
                (j.reference_id=u.id OR j.damaged_id=u.id OR j.lrv_id=u.id)
                AND NOT EXISTS (SELECT 1 FROM recovery_discards d WHERE d.kind='jobs' AND d.id=j.id))
            UNION SELECT id,role,size FROM upload_discards u
            WHERE NOT EXISTS (SELECT 1 FROM jobs j WHERE
                (j.reference_id=u.id OR j.damaged_id=u.id OR j.lrv_id=u.id)
                AND NOT EXISTS (SELECT 1 FROM recovery_discards d WHERE d.kind='jobs' AND d.id=j.id))''').fetchall()

    def _upload_referenced(self, identifier, excluding=()):
        rows = self.db.execute('''SELECT id FROM jobs j WHERE
            (reference_id=? OR damaged_id=? OR lrv_id=?)
            AND NOT EXISTS (SELECT 1 FROM recovery_discards d WHERE d.kind='jobs' AND d.id=j.id)''',
                              (identifier, identifier, identifier))
        return any(row['id'] not in excluding for row in rows)

    def _live_job_count(self):
        return self.db.execute("SELECT count(*) FROM jobs j WHERE NOT EXISTS (SELECT 1 FROM recovery_discards d WHERE d.kind='jobs' AND d.id=j.id)").fetchone()[0]

    def _upload_filename(self, row):
        if not isinstance(row['id'], str) or not IDENTIFIER.fullmatch(row['id']) or row['role'] not in ('damaged', 'reference', 'lrv'):
            raise APIError(409, 'Upload metadata needs operator attention; no copies were removed.')
        return row['id'] + ('.LRV' if row['role'] == 'lrv' else '.MP4')

    @staticmethod
    def _directory_bytes(descriptor):
        total = 0
        with os.scandir(descriptor) as entries:
            for entry in entries:
                metadata = entry.stat(follow_symlinks=False)
                if stat.S_ISREG(metadata.st_mode):
                    total += metadata.st_size
                elif stat.S_ISDIR(metadata.st_mode):
                    child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                    try:
                        total += RecoveryService._directory_bytes(child)
                    finally:
                        os.close(child)
        return total

    def _finished_storage(self):
        rows = self.db.execute("SELECT j.id FROM jobs j LEFT JOIN recovery_discards d ON d.kind='jobs' AND d.id=j.id WHERE j.status IN ('completed','failed','cancelled','interrupted') AND (d.id IS NULL OR d.pending=1)").fetchall()
        results, recoveries = 0, 0
        descriptor = os.open(self.root / 'jobs', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for row in rows:
                if not isinstance(row['id'], str) or not IDENTIFIER.fullmatch(row['id']):
                    continue
                try:
                    if not stat.S_ISDIR(os.stat(row['id'],dir_fd=descriptor,follow_symlinks=False).st_mode):
                        continue
                    job_fd = os.open(row['id'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                except FileNotFoundError:
                    continue
                try:
                    recoveries += self._directory_bytes(job_fd)
                    try:
                        metadata = os.stat('recovered.MP4',dir_fd=job_fd,follow_symlinks=False)
                        if stat.S_ISREG(metadata.st_mode):
                            results += metadata.st_size
                    except FileNotFoundError:
                        pass
                finally:
                    os.close(job_fd)
        finally:
            os.close(descriptor)
        return len(rows), results, recoveries

    def storage_snapshot(self):
        with self.lock:
            unused, size, retained_bytes = self._unused_upload_rows(), 0, 0
            finished, result_bytes, recovery_bytes = self._finished_storage()
            descriptor = os.open(self.root / 'uploads', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for row in unused:
                    try:
                        metadata = os.stat(self._upload_filename(row), dir_fd=descriptor, follow_symlinks=False)
                        if stat.S_ISREG(metadata.st_mode):
                            size += metadata.st_size
                    except FileNotFoundError:
                        pass
                retained = self.db.execute('''SELECT id,role,size FROM uploads u WHERE EXISTS
                    (SELECT 1 FROM jobs j WHERE (j.reference_id=u.id OR j.damaged_id=u.id OR j.lrv_id=u.id)
                     AND NOT EXISTS (SELECT 1 FROM recovery_discards d WHERE d.kind='jobs' AND d.id=j.id))''')
                for row in retained:
                    try:
                        metadata = os.stat(self._upload_filename(row), dir_fd=descriptor, follow_symlinks=False)
                        if stat.S_ISREG(metadata.st_mode):
                            retained_bytes += metadata.st_size
                    except FileNotFoundError:
                        pass
            finally:
                os.close(descriptor)
            return {'version': 1, 'max_storage_bytes': self.config.max_storage,
                    'used_bytes': self._storage_used(), 'reserved_bytes': self.reserved,
                    'free_disk_bytes': shutil.disk_usage(self.root).free,
                    'upload_count': self.db.execute('SELECT count(*) FROM uploads').fetchone()[0],
                    'unused_upload_count': len(unused), 'unused_upload_bytes': size,
                    'finished_job_count': finished, 'finished_result_bytes': result_bytes,
                    'finished_recovery_bytes': recovery_bytes,
                    'retained_upload_bytes': retained_bytes,
                    'busy': bool(self.active or self.pending_uploads or self.db.execute(
                        "SELECT 1 FROM batches WHERE status IN ('running','stopping')").fetchone() or self.db.execute(
                        "SELECT 1 FROM jobs WHERE status NOT IN ('completed','failed','cancelled','interrupted')").fetchone())}

    def _storage_refusal(self, message, *, needed=None, available=None):
        status = self.storage_snapshot()
        if needed is not None and available is not None:
            message += (f' Requires {needed:,} bytes ({needed / 1024**3:.2f} GiB); '
                        f'{max(0, available):,} bytes ({max(0, available) / 1024**3:.2f} GiB) are available.')
        return APIError(507, message + f" {status['unused_upload_count']} unused uploaded copies "
                        f"({status['unused_upload_bytes']} bytes), and {status['finished_job_count']} finished recoveries are retained. "
                        'Open Advanced to clear unused uploads or, after downloading wanted videos, clear finished recoveries. '
                        'You can also configure a larger storage budget with --max-storage-bytes.')

    def discard_uploads(self, value=None, *, unused=False):
        if not unused and (not isinstance(value, dict) or set(value) != {'ids'} or
                           not isinstance(value['ids'], list) or len(value['ids']) > 128 or
                           any(not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier)
                               for identifier in value['ids'])):
            raise APIError(400, 'Expected ids containing at most 128 upload identifiers.')
        with self.lock:
            if self.closed or self.storage_faults:
                raise APIError(503, 'The service is stopping or storage needs attention.')
            if self.active is not None or self.pending_uploads or self.db.execute(
                    "SELECT 1 FROM batches WHERE status IN ('running','stopping')").fetchone():
                raise APIError(409, 'Wait for uploads and recovery to finish before clearing uploaded copies.')
            identifiers = ([row['id'] for row in self._unused_upload_rows()] if unused else list(dict.fromkeys(value['ids'])))
            known, retained, missing = [], [], []
            for identifier in identifiers:
                if self._upload_referenced(identifier):
                    retained.append(identifier)
                    continue
                row = self.db.execute('SELECT id,role,size FROM uploads WHERE id=?', (identifier,)).fetchone()
                if row is None:
                    row = self.db.execute('SELECT * FROM upload_discards WHERE id=?', (identifier,)).fetchone()
                if row is None:
                    missing.append(identifier)
                else:
                    known.append(row)
            descriptor = os.open(self.root / 'uploads', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            removed, removed_bytes = [], 0
            try:
                # Validate the entire set before publishing deletion intent or
                # unlinking anything. Never follow paths or uploaded symlinks.
                for row in known:
                    try:
                        metadata = os.stat(self._upload_filename(row), dir_fd=descriptor, follow_symlinks=False)
                        if not stat.S_ISREG(metadata.st_mode):
                            raise APIError(409, 'An uploaded copy is not a regular file; no copies were removed.')
                    except FileNotFoundError:
                        pass
                # Durable tombstones make unlink/commit failures retryable.
                # Jobs cannot acquire a deleted upload ID after this commit.
                with self.db:
                    for row in known:
                        self.db.execute('INSERT OR IGNORE INTO upload_discards VALUES (?,?,?)', tuple(row))
                        self.db.execute('DELETE FROM uploads WHERE id=?', (row['id'],))
                for row in known:
                    filename = self._upload_filename(row)
                    try:
                        metadata = os.stat(filename, dir_fd=descriptor, follow_symlinks=False)
                        if not stat.S_ISREG(metadata.st_mode):
                            raise APIError(409, 'An uploaded copy changed during cleanup; retry after checking storage.')
                        os.unlink(filename, dir_fd=descriptor)
                        removed_bytes += metadata.st_size
                    except FileNotFoundError:
                        pass
                    removed.append(row['id'])
                with self.db:
                    self.db.executemany('DELETE FROM upload_discards WHERE id=?', [(identifier,) for identifier in removed])
            finally:
                os.close(descriptor)
            response = {'version': 1, 'discarded_count': len(removed), 'discarded_bytes': removed_bytes,
                        'storage': self.storage_snapshot()}
            if unused:
                response['retained_count'] = self.db.execute('SELECT count(*) FROM uploads').fetchone()[0]
            else:
                response.update(discarded_ids=removed, retained_ids=retained, missing_ids=missing)
            return response

    def discard_recoveries(self, value=None, *, finished=False, _resume=False):
        keys = ('batch_ids', 'job_ids', 'upload_ids')
        if not finished and (not isinstance(value, dict) or set(value)-set(keys) or
                any(not isinstance(value.get(key,[]),list) or (not _resume and len(value.get(key,[]))>128) or
                    any(not isinstance(identifier,str) or not IDENTIFIER.fullmatch(identifier)
                        for identifier in value.get(key,[])) for key in keys)):
            raise APIError(400, 'Expected batch_ids, job_ids and upload_ids with at most 128 identifiers each.')
        with self.lock:
            if self.closed or self.storage_faults:
                raise APIError(503, 'The service is stopping or storage needs attention.')
            if self.active is not None or self.pending_uploads or self.db.execute(
                    "SELECT 1 FROM jobs WHERE status NOT IN ('completed','failed','cancelled','interrupted')").fetchone() or self.db.execute(
                    "SELECT 1 FROM batches WHERE status IN ('running','stopping')").fetchone():
                raise APIError(409, 'Wait for all uploads and recovery to finish before clearing recoveries.')
            if finished:
                value = {
                    'batch_ids':[row['id'] for row in self.db.execute("SELECT b.id FROM batches b LEFT JOIN recovery_discards d ON d.kind='batches' AND d.id=b.id WHERE b.status IN ('completed','failed','cancelled','interrupted') AND (d.id IS NULL OR d.pending=1)")],
                    'job_ids':[row['id'] for row in self.db.execute("SELECT j.id FROM jobs j LEFT JOIN recovery_discards d ON d.kind='jobs' AND d.id=j.id WHERE j.status IN ('completed','failed','cancelled','interrupted') AND (d.id IS NULL OR d.pending=1)")],
                    'upload_ids':[row['id'] for row in self._unused_upload_rows()]}
            selected, missing = {}, {}
            for table,key in (('batches','batch_ids'),('jobs','job_ids')):
                selected[table], missing[table] = {}, []
                for identifier in dict.fromkeys(value.get(key,[])):
                    row = self.db.execute(f'SELECT * FROM {table} WHERE id=?',(identifier,)).fetchone()
                    if row is None:
                        missing[table].append(identifier)
                    elif row['status'] not in TERMINAL:
                        raise APIError(409, 'Only finished recoveries can be cleared.')
                    else:
                        selected[table][identifier] = row
            for identifier in selected['batches']:
                for row in self.db.execute('SELECT j.* FROM batch_clips c JOIN jobs j ON j.id=c.job_id WHERE c.batch_id=?',(identifier,)):
                    if row['status'] not in TERMINAL:
                        raise APIError(409, 'Every clip in a batch must finish before clearing it.')
                    selected['jobs'][row['id']] = row
            # Inputs shared with an unselected, uncleared job remain available.
            candidates = dict.fromkeys(value.get('upload_ids',[]))
            for row in selected['jobs'].values():
                for role in ('reference_id','damaged_id','lrv_id'):
                    if row[role] is not None:
                        candidates[row[role]] = None
            uploads, retained, missing_uploads = {}, [], []
            for identifier in candidates:
                if not isinstance(identifier,str) or not IDENTIFIER.fullmatch(identifier):
                    raise APIError(409, 'Recovery input metadata needs operator attention; nothing was cleared.')
                if self._upload_referenced(identifier, selected['jobs']):
                    retained.append(identifier)
                    continue
                row = self.db.execute('SELECT id,role,size FROM uploads WHERE id=?',(identifier,)).fetchone()
                if row is None:
                    row = self.db.execute('SELECT * FROM upload_discards WHERE id=?',(identifier,)).fetchone()
                if row is None:
                    missing_uploads.append(identifier)
                else:
                    uploads[identifier] = row
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            job_fd = os.open(self.root/'jobs',flags)
            upload_fd = None
            directories, sizes, upload_sizes = set(), {}, {}
            newly = [identifier for identifier in selected['jobs'] if not self.db.execute(
                "SELECT 1 FROM recovery_discards WHERE kind='jobs' AND id=? AND pending=0",(identifier,)).fetchone()]
            try:
                upload_fd = os.open(self.root/'uploads',flags)
                if not shutil.rmtree.avoids_symlink_attacks:
                    raise APIError(409, 'Safe directory cleanup is unavailable on this system.')
                # Validate all selected namespaces before committing any intent.
                for identifier in selected['jobs']:
                    if not IDENTIFIER.fullmatch(identifier):
                        raise APIError(409, 'Invalid recovery metadata; nothing was cleared.')
                    try:
                        metadata = os.stat(identifier,dir_fd=job_fd,follow_symlinks=False)
                        if not stat.S_ISDIR(metadata.st_mode):
                            raise APIError(409, 'A recovery directory is not a regular directory; nothing was cleared.')
                        descriptor = os.open(identifier,flags,dir_fd=job_fd)
                        try:
                            sizes[identifier] = self._directory_bytes(descriptor)
                        finally:
                            os.close(descriptor)
                        directories.add(identifier)
                    except FileNotFoundError:
                        pass
                for identifier,row in uploads.items():
                    try:
                        metadata = os.stat(self._upload_filename(row),dir_fd=upload_fd,follow_symlinks=False)
                        if not stat.S_ISREG(metadata.st_mode):
                            raise APIError(409, 'An uploaded copy is not a regular file; nothing was cleared.')
                        upload_sizes[identifier] = metadata.st_size
                    except FileNotFoundError:
                        pass
                # Metadata marks become visible atomically before filesystem
                # removal. A crash cannot resurrect or rerun these job IDs.
                with self.db:
                    for table in ('jobs','batches'):
                        for identifier in selected[table]:
                            self.db.execute('INSERT OR IGNORE INTO recovery_discards VALUES (?,?,1,?)',
                                            (table,identifier,time.time()))
                    for row in uploads.values():
                        self.db.execute('INSERT OR IGNORE INTO upload_discards VALUES (?,?,?)',tuple(row))
                        self.db.execute('DELETE FROM uploads WHERE id=?',(row['id'],))
                for identifier in directories:
                    shutil.rmtree(identifier,dir_fd=job_fd)
                for identifier,row in uploads.items():
                    try:
                        metadata = os.stat(self._upload_filename(row),dir_fd=upload_fd,follow_symlinks=False)
                        if not stat.S_ISREG(metadata.st_mode):
                            raise APIError(409, 'An uploaded copy changed during cleanup; check storage and retry.')
                        os.unlink(self._upload_filename(row),dir_fd=upload_fd)
                    except FileNotFoundError:
                        pass
                with self.db:
                    for table in ('jobs','batches'):
                        self.db.executemany('UPDATE recovery_discards SET pending=0 WHERE kind=? AND id=?',
                                            [(table,identifier) for identifier in selected[table]])
                    self.db.executemany('DELETE FROM events WHERE job_id=?',[(identifier,) for identifier in selected['jobs']])
                    self.db.executemany('DELETE FROM upload_discards WHERE id=?',[(identifier,) for identifier in uploads])
            finally:
                if upload_fd is not None:
                    os.close(upload_fd)
                os.close(job_fd)
            return {'version':1, 'discarded_batch_ids':list(selected['batches']),
                    'discarded_job_ids':list(selected['jobs']), 'discarded_upload_ids':list(uploads),
                    'retained_upload_ids':retained, 'missing_batch_ids':missing['batches'],
                    'missing_job_ids':missing['jobs'], 'missing_upload_ids':missing_uploads,
                    'discarded_count':len(newly)+len(uploads),
                    'discarded_bytes':sum(sizes.values())+sum(upload_sizes.values()),
                    'storage':self.storage_snapshot()}

    def _cleanup_terminal_working_dirs(self):
        """Reclaim only orphan engine workspaces; caller holds self.lock."""
        try:
            if not shutil.rmtree.avoids_symlink_attacks:
                raise OSError('Safe directory cleanup is not supported on this platform.')
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            jobs_fd = os.open(self.root / 'jobs', flags)
            try:
                rows = self.db.execute('SELECT id FROM jobs WHERE status IN (?,?,?,?)',
                                       tuple(sorted(TERMINAL))).fetchall()
                for row in rows:
                    identifier = row['id']
                    if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
                        continue
                    try:
                        metadata = os.stat(identifier, dir_fd=jobs_fd, follow_symlinks=False)
                        if not stat.S_ISDIR(metadata.st_mode):
                            continue
                        job_fd = os.open(identifier, flags, dir_fd=jobs_fd)
                    except FileNotFoundError:
                        continue
                    try:
                        with os.scandir(job_fd) as entries:
                            names = [entry.name for entry in entries
                                     if entry.name.startswith('.recover-gopro-') and
                                     entry.is_dir(follow_symlinks=False)]
                        for name in names:
                            # FD-relative rmtree refuses a replaced top-level
                            # symlink and unlinks nested links without following
                            # them. Neither job IDs nor workspace names are paths.
                            shutil.rmtree(name, dir_fd=job_fd)
                    finally:
                        os.close(job_fd)
            finally:
                os.close(jobs_fd)
        except OSError as exc:
            raise APIError(507, 'Could not clean previous temporary working files. '
                           'Check the private data directory and its permissions before trying again. '
                           'Uploaded copies and completed results have been kept.') from exc

    def upload(self, role, name, length, stream):
        if role not in ('reference', 'damaged', 'lrv'):
            raise APIError(400, 'Expected reference, damaged, or lrv upload role.')
        if not isinstance(name, str) or not name or len(name) > 240 or any(ord(c) < 32 for c in name) or '/' in name or '\\' in name:
            raise APIError(400, 'Provide a filename without directories or control characters.')
        if Path(name).suffix.lower() != ('.lrv' if role == 'lrv' else '.mp4'):
            raise APIError(400, 'Upload extension does not match its role.')
        if not 0 < length <= self.config.max_upload:
            raise APIError(413, 'Upload exceeds the configured size limit or is empty.')
        with self.lock:
            if self.closed:
                raise APIError(503, 'The service is stopping.')
            if self.storage_faults:
                raise APIError(503, 'Storage failed. Restore free space and restart the service.')
            if self.active is None:
                self._cleanup_terminal_working_dirs()
            count = self.db.execute('SELECT count(*) FROM uploads').fetchone()[0]
            if count + self.pending_uploads >= self.config.max_uploads:
                raise self._storage_refusal('The configured upload-count limit has been reached.')
            used = self._storage_used()
            if used + self.reserved + length > self.config.max_storage:
                raise self._storage_refusal('The configured storage quota cannot fit this upload.',
                                            needed=length, available=self.config.max_storage-used-self.reserved)
            free = shutil.disk_usage(self.root).free
            if free < self.reserved + length:
                raise self._storage_refusal('The disk does not have enough free space for this upload.',
                                            needed=length, available=free-self.reserved)
            self.reserved += length
            self.pending_uploads += 1
        identifier = uuid.uuid4().hex
        row = {'id': identifier, 'role': role}
        path = self._upload_path(row)
        temporary = path.with_suffix('.partial')
        try:
            with temporary.open('xb') as target:
                os.chmod(temporary, 0o600)
                remaining = length
                while remaining:
                    chunk = stream.read(min(65536, remaining))
                    if not chunk:
                        raise APIError(400, 'Upload ended before Content-Length bytes arrived.')
                    target.write(chunk)
                    remaining -= len(chunk)
            with self.lock:
                if self.closed or self.storage_faults:
                    raise APIError(503, 'The service is stopping.')
                with self.db:
                    temporary.rename(path)
                    self.db.execute('INSERT INTO uploads VALUES (?,?,?,?)', (identifier, role, name, length))
            return {'id': identifier, 'role': role, 'name': name, 'size_bytes': length}
        except BaseException:
            temporary.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            raise
        finally:
            with self.lock:
                self.reserved -= length
                self.pending_uploads -= 1

    def submit(self, value, *, _queued=None):
        if not isinstance(value, dict) or set(value) - {'reference_id', 'damaged_id', 'lrv_id', 'request_id'}:
            raise APIError(400, 'Expected upload identifiers and optional request_id.')
        key = value.get('request_id', uuid.uuid4().hex)
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', key):
            raise APIError(400, 'Invalid request_id.')
        with self.lock:
            if self.closed:
                raise APIError(503, 'The service is stopping.')
            if self.storage_faults:
                raise APIError(503, 'Storage failed. Restore free space and restart the service.')
            cleared = self.db.execute("SELECT j.id FROM jobs j JOIN recovery_discards d ON d.kind='jobs' AND d.id=j.id WHERE j.request_key=?",(key,)).fetchone()
            if cleared:
                raise APIError(410, 'This recovery request was cleared. Start a new recovery with a new request_id.')
            chosen = []
            for role in ('reference', 'damaged', 'lrv'):
                identifier = value.get(role + '_id')
                if role == 'lrv' and identifier is None:
                    chosen.append(None)
                    continue
                row = self._row('uploads', identifier)
                if row['role'] != role:
                    raise APIError(400, 'Upload role does not match the job input.')
                chosen.append(row)
            ids = tuple(row['id'] if row else None for row in chosen)
            old = self.db.execute('SELECT * FROM jobs WHERE request_key=?', (key,)).fetchone()
            if old:
                if ids != (old['reference_id'], old['damaged_id'], old['lrv_id']):
                    raise APIError(409, 'request_id was already used for different inputs.')
                if _queued is None:
                    return self.snapshot(old['id'])
                if old['id'] != _queued or old['status'] != 'queued':
                    raise APIError(409, 'The queued clip has already started.')
            elif _queued is not None:
                raise APIError(404, 'Unknown queued clip.')
            if _queued is None and self.db.execute("SELECT 1 FROM batches WHERE status IN ('running','stopping')").fetchone():
                raise APIError(409, 'A batch is already running.')
            if self.active is not None:
                raise APIError(409, 'A recovery is already running. This foundation supports one active job.')
            self._cleanup_terminal_working_dirs()
            if _queued is None and self._live_job_count() >= self.config.max_jobs:
                raise APIError(507, 'Job retention limit reached. Stop the service and clean storage.')
            needed = max(chosen[1]['size'] * 3, 16 * 1024**2)
            used = self._storage_used()
            if used + self.reserved + needed > self.config.max_storage:
                raise self._storage_refusal('The configured storage quota cannot fit recovery intermediates and result.',
                                            needed=needed, available=self.config.max_storage-used-self.reserved)
            free = shutil.disk_usage(self.root).free
            if free < self.reserved + needed:
                raise self._storage_refusal('The disk does not have enough free space for recovery intermediates and result.',
                                            needed=needed, available=free-self.reserved)
            identifier = _queued or uuid.uuid4().hex
            directory = self.root / 'jobs' / identifier
            directory.mkdir(mode=0o700)
            output = directory / 'recovered.MP4'
            now = time.time()
            try:
                with self.db:
                    if _queued:
                        self.db.execute("UPDATE jobs SET status='running',updated=?,usage_started=? WHERE id=?", (now, now if self.usage_enabled else None, identifier))
                    else:
                        self.db.execute('INSERT INTO jobs (id,request_key,reference_id,damaged_id,lrv_id,status,created,updated,usage_started) VALUES (?,?,?,?,?,?,?,?,?)',
                                        (identifier, key, *ids, 'running', now, now, now if self.usage_enabled else None))
            except BaseException:
                directory.rmdir()
                raise
            if self.usage_enabled:
                sentry_reporting.capture_usage('gopro.recovery',
                    {**self._usage_job_attributes(self._row('jobs', identifier)), 'outcome': 'started', 'stage': 'preparing'})
            request = {'version': 1, 'job_id': identifier, 'reference': str(self._upload_path(chosen[0])),
                       'damaged': str(self._upload_path(chosen[1])), 'lrv': str(self._upload_path(chosen[2])) if chosen[2] else None,
                       'output': str(output)}
            read_fd, write_fd = os.pipe()
            try:
                child = subprocess.Popen([sys.executable, '-B', str(Path(__file__).with_name('supervise.py')),
                    '--control-fd', str(read_fd), '--worker', str(self.config.worker.resolve()),
                    '--ffmpeg', self.config.ffmpeg, '--ffprobe', self.config.ffprobe,
                    '--directory', str(directory)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, pass_fds=(read_fd, self.lockfile.fileno()), start_new_session=True,
                    env={'PATH': '/usr/bin:/bin', 'PYTHONUNBUFFERED': '1', 'PYTHONUTF8': '1',
                         'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONOPTIMIZE': '0',
                         **worker_environment()})
            except OSError:
                os.close(read_fd)
                os.close(write_fd)
                self._finish(identifier, 'failed', {'code': 'worker_start', 'message': 'Could not start the recovery worker.'})
                return self.snapshot(identifier)
            os.close(read_fd)
            active = {'id': identifier, 'child': child, 'control': write_fd, 'cancelled': False}
            active['report_crash'] = self.reporting_enabled and self.backend_reporting_configured()
            active['reserved'] = needed
            self.reserved += needed
            self.active = active
            thread = threading.Thread(target=self._run, args=(active, request), daemon=True)
            active['thread'] = thread
            thread.start()
            return self.snapshot(identifier)

    def submit_batch(self, value):
        if not isinstance(value, dict) or set(value) != {'request_id', 'clips'}:
            raise APIError(400, 'Expected request_id and clips.')
        key, clips = value['request_id'], value['clips']
        if not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', key):
            raise APIError(400, 'Invalid request_id.')
        if not isinstance(clips, list) or not 1 <= len(clips) <= 32:
            raise APIError(400, 'Choose between 1 and 32 clips per batch.')
        with self.lock:
            if self.closed or self.storage_faults:
                raise APIError(503, 'The service is stopping or storage needs attention.')
            cleared = self.db.execute("SELECT b.id FROM batches b WHERE b.request_key=? AND (EXISTS (SELECT 1 FROM recovery_discards d WHERE d.kind='batches' AND d.id=b.id) OR EXISTS (SELECT 1 FROM batch_clips c JOIN recovery_discards d ON d.kind='jobs' AND d.id=c.job_id WHERE c.batch_id=b.id))",(key,)).fetchone()
            if cleared:
                raise APIError(410, 'This batch request was cleared. Start a new batch with a new request_id.')
            normalized, clients, damaged = [], set(), set()
            sizes = []
            for clip in clips:
                if not isinstance(clip, dict) or set(clip) - {'client_id', 'reference_id', 'damaged_id', 'lrv_id'}:
                    raise APIError(400, 'Expected clip identifiers, not file paths.')
                client = clip.get('client_id')
                if not isinstance(client, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', client) or client in clients:
                    raise APIError(400, 'Each clip needs a unique valid client_id.')
                clients.add(client)
                item = {'client_id': client}
                for role in ('reference', 'damaged', 'lrv'):
                    identifier = clip.get(role + '_id')
                    if role == 'lrv' and identifier is None:
                        item['lrv_id'] = None
                        continue
                    row = self._row('uploads', identifier)
                    if row['role'] != role:
                        raise APIError(400, 'Upload role does not match the clip input.')
                    item[role + '_id'] = identifier
                    if role == 'damaged':
                        if identifier in damaged:
                            raise APIError(400, 'A damaged upload can appear only once in a batch.')
                        damaged.add(identifier)
                        sizes.append(row['size'])
                normalized.append(item)
            encoded = json.dumps(normalized, sort_keys=True)
            old = self.db.execute('SELECT * FROM batches WHERE request_key=?', (key,)).fetchone()
            if old:
                if old['inputs'] != encoded:
                    raise APIError(409, 'request_id was already used for different clips.')
                return self.batch_snapshot(old['id'])
            if self.active is not None or self.db.execute("SELECT 1 FROM batches WHERE status IN ('running','stopping')").fetchone():
                raise APIError(409, 'A recovery or batch is already running.')
            self._cleanup_terminal_working_dirs()
            if self._live_job_count() + len(clips) > self.config.max_jobs:
                raise APIError(507, 'Job retention limit reached. Stop the service and clean storage.')
            # Retained outputs accumulate across a batch. Admission estimates all
            # outputs plus the largest clip's workspace, rather than reserving
            # simultaneous workers. Each launch also rechecks actual free space.
            needed = sum(sizes) + max(max(sizes) * 3, 16 * 1024**2)
            used = self._storage_used()
            if used + self.reserved + needed > self.config.max_storage:
                raise self._storage_refusal('The configured storage quota cannot fit batch results and working files.',
                                            needed=needed, available=self.config.max_storage-used-self.reserved)
            free = shutil.disk_usage(self.root).free
            if free < self.reserved + needed:
                raise self._storage_refusal('The disk does not have enough free space for batch results and working files.',
                                            needed=needed, available=free-self.reserved)
            identifier, now = uuid.uuid4().hex, time.time()
            with self.db:
                self.db.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)',
                                (identifier, key, encoded, 'running', now, now))
                for position, item in enumerate(normalized):
                    job = uuid.uuid4().hex
                    self.db.execute('INSERT INTO jobs (id,request_key,reference_id,damaged_id,lrv_id,status,created,updated) VALUES (?,?,?,?,?,?,?,?)',
                                    (job, 'batch-' + job, item['reference_id'], item['damaged_id'], item['lrv_id'], 'queued', now, now))
                    self.db.execute('INSERT INTO batch_clips VALUES (?,?,?,?)',
                                    (identifier, position, item['client_id'], job))
            self._advance_batch()
            return self.batch_snapshot(identifier)

    def _advance_batch(self):
        """Called only under self.lock, after the previous worker is reaped."""
        try:
            self._advance_batch_locked()
        except (OSError, sqlite3.Error):
            self.storage_faults['batch'] = {'code': 'storage_failed',
                'message': 'Could not persist batch progress. Restore storage and restart the service.'}

    def _advance_batch_locked(self):
        if self.active is not None or self.closed or self.storage_faults:
            return
        pending = self.db.execute("SELECT j.id FROM batches b JOIN batch_clips c ON c.batch_id=b.id JOIN jobs j ON j.id=c.job_id WHERE b.status='stopping' AND j.status='queued'").fetchall()
        for row in pending:
            self._finish(row['id'], 'cancelled')
        with self.db:
            self.db.execute("UPDATE batches SET status='cancelled',updated=? WHERE status='stopping'", (time.time(),))
        batch = self.db.execute("SELECT id FROM batches WHERE status='running'").fetchone()
        if batch is None:
            return
        while self.active is None:
            row = self.db.execute("SELECT j.* FROM batch_clips c JOIN jobs j ON j.id=c.job_id WHERE c.batch_id=? AND j.status='queued' ORDER BY c.position LIMIT 1", (batch['id'],)).fetchone()
            if row is None:
                with self.db:
                    self.db.execute("UPDATE batches SET status='completed',updated=? WHERE id=?", (time.time(), batch['id']))
                return
            request = {role + '_id': row[role + '_id'] for role in ('reference', 'damaged', 'lrv')}
            request['request_id'] = row['request_key']
            try:
                self.submit(request, _queued=row['id'])
            except (APIError, OSError) as exc:
                self._finish(row['id'], 'failed', {'code': 'batch_admission',
                             'message': exc.message if isinstance(exc, APIError) else 'Could not prepare the clip working directory.'})
            except sqlite3.Error:
                # Do not launch additional workers when queue state is uncertain.
                self.storage_faults[row['id']] = {'code': 'storage_failed',
                    'message': 'Could not persist batch progress. Restore storage and restart the service.'}
                return

    def batch_snapshot(self, identifier):
        with self.lock:
            batch = self._row('batches', identifier)
            clips = []
            for row in self.db.execute('SELECT * FROM batch_clips WHERE batch_id=? ORDER BY position', (identifier,)):
                clips.append({'client_id': row['client_id'], **self.snapshot(row['job_id'])})
            fault = next(iter(self.storage_faults.values()), None) if batch['status'] in ('running', 'stopping') else None
            if fault:
                for clip in clips:
                    if clip['status'] == 'queued':
                        clip.update(status='interrupted', error=fault)
            return {'version': 1, 'id': identifier, 'status': 'interrupted' if fault else batch['status'],
                    'error': fault,
                    'created': batch['created'], 'updated': max([batch['updated']] + [item['updated'] for item in clips]),
                    'clips': clips}

    def cancel_batch(self, identifier, *, stop=False, job_id=None):
        with self.lock:
            batch = self._row('batches', identifier)
            if batch['status'] not in ('running', 'stopping'):
                return self.batch_snapshot(identifier)
            rows = self.db.execute('SELECT j.id,j.status FROM batch_clips c JOIN jobs j ON j.id=c.job_id WHERE c.batch_id=? ORDER BY c.position', (identifier,)).fetchall()
            if not stop and not any(row['id'] == job_id for row in rows):
                raise APIError(400, 'Identify the clip to cancel using its job_id.')
            if stop:
                # Persist stop intent before signalling. A worker completion can
                # never race this lock and start another queued clip afterward.
                with self.db:
                    self.db.execute("UPDATE batches SET status='stopping',updated=? WHERE id=?", (time.time(), identifier))
                # Once stop intent is durable, signal the current worker before
                # touching queued events. A later disk/SQLite failure must not
                # strand a worker while the client sees a stopping batch.
                if self.active and any(row['id'] == self.active['id'] for row in rows):
                    self.active['cancelled'] = True
                    self._signal(self.active)
                for row in rows:
                    if row['status'] == 'queued':
                        self._finish(row['id'], 'cancelled')
            for row in rows:
                if self.active and self.active['id'] == row['id'] and (stop or row['id'] == job_id):
                    self.cancel(row['id'])
                    break
            self._advance_batch()
            return self.batch_snapshot(identifier)

    def _run(self, active, request):
        child, identifier = active['child'], active['id']
        terminal = None
        malformed = False
        storage_error = threading.Event()

        def diagnostics():
            decoder = codecs.getincrementaldecoder('utf-8')('replace')
            while True:
                chunk = child.stderr.read1(4096)
                text = decoder.decode(chunk, final=not chunk)
                if text:
                    with self.lock:
                        try:
                            if not storage_error.is_set():
                                self._event(identifier, {'event': 'diagnostic', 'text': text.replace(str(self.root), '[storage]')})
                        except (OSError, sqlite3.Error):
                            # Continue draining the pipe after storage failure;
                            # otherwise a blocked stderr writer can prevent exit.
                            storage_error.set()
                            self._signal(active)
                if not chunk:
                    break

        log = threading.Thread(target=diagnostics, daemon=True)
        log.start()
        try:
            child.stdin.write(json.dumps(request).encode())
            child.stdin.close()
            while True:
                line = child.stdout.readline(65537)
                if not line:
                    break
                if len(line) > 65536:
                    malformed = True
                    self._signal(active)
                    break
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict) or type(event.get('version')) is not int or event['version'] != 1 or event.get('job_id') != identifier:
                        raise ValueError('Invalid worker event')
                    if terminal is not None:
                        raise ValueError('Worker event after terminal event')
                    kind = event.get('event')
                    if kind in ('completed', 'failed', 'cancelled'):
                        terminal = event
                    elif kind == 'stage':
                        index = event.get('index')
                        if (type(index) is not int or not 1 <= index <= 7 or
                                type(event.get('total')) is not int or event['total'] != 7 or
                                event.get('stage') != WORKER_STAGES[index - 1]):
                            raise ValueError('Invalid stage')
                        safe = {key: event[key] for key in ('event', 'stage', 'index', 'total')}
                        with self.lock:
                            self.db.execute('UPDATE jobs SET stage=? WHERE id=?', (json.dumps(safe), identifier))
                            self._event(identifier, safe)
                    elif kind == 'started':
                        with self.lock:
                            self._event(identifier, {'event': 'started'})
                    else:
                        raise ValueError('Unknown worker event')
                except (ValueError, TypeError, KeyError):
                    malformed = True
                    self._signal(active)
                    break
        except sqlite3.Error:
            storage_error.set()
            self._signal(active)
        except (OSError, ValueError):
            malformed = True
            self._signal(active)
        finally:
            # The supervisor enforces a five-second cancellation deadline.
            code = child.wait()
            log.join()
            child.stdout.close()
            child.stderr.close()
            if not child.stdin.closed:
                child.stdin.close()
            os.close(active['control'])
            with self.lock:
                path = Path(request['output'])
                try:
                    if storage_error.is_set():
                        raise sqlite3.OperationalError('Could not persist worker events')
                    unexpected = code != 0 and (terminal is None or
                        terminal.get('event') == 'failed' and terminal.get('code') == 'worker_failed')
                    if (not active['cancelled'] and not malformed and unexpected
                            and active['report_crash'] and self.reporting_enabled):
                        sentry_reporting.capture_worker_failure()
                    self._settle(identifier, path, terminal, malformed, code, active['cancelled'])
                except (OSError, sqlite3.Error):
                    try:
                        self.db.rollback()
                    except sqlite3.Error:
                        pass
                    self.storage_faults[identifier] = {'code': 'storage_failed',
                        'message': 'Could not persist the recovery result. Restore free space and restart the service.'}
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
                finally:
                    self.active = None
                    self.reserved -= active['reserved']
                    try:
                        self._cleanup_terminal_working_dirs()
                    except APIError:
                        # The next admission reports actionable cleanup failure;
                        # retain an already validated result in the meantime.
                        pass
                    self._advance_batch()

    def _settle(self, identifier, path, terminal, malformed, code, cancelled):
        if (not malformed and terminal and terminal['event'] == 'completed' and
                code == 0 and path.is_file() and not path.is_symlink()):
            raw = terminal.get('result')
            if self._valid_result(raw, path):
                result = {key: raw[key] for key in ('duration_seconds', 'container_duration_seconds',
                    'skipped_seconds', 'frame_rate', 'width', 'height', 'telemetry_included')}
                damaged = self._row('uploads', self._row('jobs', identifier)['damaged_id'])
                result.update(output_name=Path(damaged['name']).stem + '-fixed.MP4',
                              size_bytes=path.stat().st_size, download_url=f'/api/jobs/{identifier}/result')
                self._finish(identifier, 'completed', result=result)
            else:
                path.unlink(missing_ok=True)
                self._finish(identifier, 'failed', {'code': 'worker_protocol', 'message': 'Invalid recovery result.'})
        else:
            path.unlink(missing_ok=True)
            if cancelled or (terminal and terminal['event'] == 'cancelled'):
                self._finish(identifier, 'cancelled')
            else:
                message = 'The recovery worker failed. Inspect diagnostic events.'
                if terminal and terminal['event'] == 'failed':
                    message = str(terminal.get('message', message))[:4096].replace(str(self.root), '[storage]')
                self._finish(identifier, 'failed', {'code': 'worker_protocol' if malformed else 'recovery_failed', 'message': message})

    @staticmethod
    def _valid_result(raw, path):
        if not isinstance(raw, dict) or raw.get('output') != str(path):
            return False
        for key in ('duration_seconds', 'container_duration_seconds', 'skipped_seconds'):
            value = raw.get(key)
            try:
                valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
            except OverflowError:
                valid = False
            if not valid:
                return False
        return (raw['duration_seconds'] > 0 and
                isinstance(raw.get('frame_rate'), str) and
                bool(re.fullmatch(r'[1-9][0-9]*/[1-9][0-9]*', raw['frame_rate'])) and
                type(raw.get('width')) is int and raw['width'] > 0 and
                type(raw.get('height')) is int and raw['height'] > 0 and
                type(raw.get('telemetry_included')) is bool)

    @staticmethod
    def _signal(active):
        try:
            os.kill(active['child'].pid, signal.SIGINT)
        except ProcessLookupError:
            pass

    def cancel(self, identifier):
        with self.lock:
            self._row('jobs', identifier)
            if self.active and self.active['id'] == identifier:
                self.active['cancelled'] = True
                try:
                    with self.db:
                        self.db.execute('UPDATE jobs SET status=?,updated=? WHERE id=?',
                                        ('cancelling', time.time(), identifier))
                finally:
                    # Cancellation must still stop the process if persisting
                    # its intermediate UI state fails. Settlement/restart will
                    # reconcile durable state afterward.
                    self._signal(self.active)
            return self.snapshot(identifier)

    def snapshot(self, identifier):
        with self.lock:
            row = self._row('jobs', identifier)
            fault = self.storage_faults.get(identifier)
            return {'version': 1, 'job_id': identifier, 'status': 'failed' if fault else row['status'],
                    'created': row['created'], 'updated': row['updated'],
                    'stage': json.loads(row['stage']) if row['stage'] else None,
                    'result': None if fault else json.loads(row['result']) if row['result'] else None,
                    'error': fault or (json.loads(row['error']) if row['error'] else None),
                    'last_sequence': row['next_sequence'] - 1}

    def events(self, identifier, after=0):
        with self.lock:
            snapshot = self.snapshot(identifier)
            first = self.db.execute('SELECT min(sequence) FROM events WHERE job_id=?', (identifier,)).fetchone()[0]
            rows = self.db.execute('SELECT payload FROM events WHERE job_id=? AND sequence>? ORDER BY sequence LIMIT 64', (identifier, after)).fetchall()
            return {'version': 1, 'job_id': identifier, 'status': snapshot['status'],
                    'first_sequence': first, 'last_sequence': snapshot['last_sequence'],
                    'gap': bool(first and after < first - 1),
                    'events': [json.loads(row['payload']) for row in rows]}

    def backend_reporting_configured(self):
        return (sentry_reporting.valid_dsn(os.environ.get('GOPRO_SENTRY_BACKEND_DSN'))
                and sentry_reporting.sdk_available())

    def web_reporting_configured(self):
        sdk_bundle = UI_ROOT / 'sentry-sdk.js'
        return (sentry_reporting.valid_dsn(os.environ.get('GOPRO_SENTRY_WEB_DSN'))
                and sdk_bundle.is_file() and not sdk_bundle.is_symlink())

    def reporting_configured(self):
        return self.web_reporting_configured() or self.backend_reporting_configured()

    def reporting_status(self):
        web_dsn = os.environ.get('GOPRO_SENTRY_WEB_DSN')
        web_configured = self.web_reporting_configured()
        backend_configured = self.backend_reporting_configured()
        enabled = bool(self.reporting_enabled and (web_configured or backend_configured))
        result = {'metadata': application_metadata(),
                  'configured': bool(web_configured or backend_configured),
                  'enabled': enabled, 'webConfigured': bool(web_configured),
                  'backendConfigured': bool(backend_configured),
                  'usageConfigured': bool(backend_configured), 'usageEnabled': bool(self.usage_enabled),
                  'consentDecided': self.consent_version >= CONSENT_VERSION}
        if enabled and web_configured:
            result['dsn'] = web_dsn
        return result

    def _configure_reporting(self):
        sentry_reporting.configure(os.environ.get('GOPRO_SENTRY_BACKEND_DSN'),
            self.reporting_enabled and self.backend_reporting_configured(), 'web-server', self.usage_enabled)

    def set_reporting_enabled(self, enabled):
        return self.set_reporting_preferences(crash=enabled)

    def set_reporting_preferences(self, crash=None, usage=None, consent=None):
        if any(value is not None and type(value) is not bool for value in (crash, usage, consent)):
            raise APIError(400, 'Expected boolean reporting preferences.')
        with self.lock:
            if consent is not None:
                crash = consent and self.reporting_configured()
                usage = consent and self.backend_reporting_configured()
            if crash and not self.reporting_configured() or usage and not self.backend_reporting_configured():
                raise APIError(409, 'Reporting is not configured for this service.')
            next_crash = self.reporting_enabled if crash is None else crash
            next_usage = self.usage_enabled if usage is None else usage
            next_version = CONSENT_VERSION if usage is not None else self.consent_version
            with self.db:
                self.db.execute("INSERT INTO settings(key,value) VALUES('consent_version',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (str(next_version),))
                for key, value in (('sentry_opt_in', next_crash), ('usage_opt_in', next_usage), ('consent_decided', True)):
                    self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                    (key, '1' if value else '0'))
                if self.usage_enabled and not next_usage:
                    # Withdrawal discards eligibility for in-progress jobs. Re-enabling
                    # later must not backfill repairs that began under older consent.
                    self.db.execute('UPDATE jobs SET usage_started=NULL WHERE status NOT IN (?,?,?,?)', tuple(TERMINAL))
            self.reporting_enabled, self.usage_enabled = next_crash, next_usage
            if not next_crash and self.active:
                # Revocation is permanent for this job, even if consent returns.
                self.active['report_crash'] = False
            self.consent_decided = True
            self.consent_version = next_version
            self._configure_reporting()
            return self.reporting_status()

    def record_ui_usage(self, value):
        if not isinstance(value, dict) or not permitted('gopro.usage', value) or 'action' not in value:
            raise APIError(400, 'Invalid usage event.')
        with self.lock:
            now = time.monotonic()
            if now - self.usage_window >= 60:
                self.usage_window, self.usage_requests = now, 0
            self.usage_requests += 1
            if self.usage_requests <= 120 and self.usage_enabled:
                sentry_reporting.capture_usage('gopro.usage', value)
        return {'accepted': True}

    def result(self, identifier):
        with self.lock:
            snapshot = self.snapshot(identifier)
            if snapshot['status'] != 'completed':
                raise APIError(409, 'A validated result is not available for this job.')
            path = self.root / 'jobs' / identifier / 'recovered.MP4'
            if not path.is_file() or path.is_symlink():
                raise APIError(410, 'The completed result is no longer present.')
            return path, snapshot['result']['output_name']

    def close(self):
        with self.lock:
            self.closed = True
            active = self.active
            if active:
                active['cancelled'] = True
                self._signal(active)
        if active:
            active['thread'].join()
        with self.lock:
            self.db.close()
            self.lockfile.close()


def loopback_origin_hosts(origin):
    """Only loopback browser origins are allowed, including mapped container ports."""
    try:
        parsed = urlsplit(origin)
        port = parsed.port if parsed.port is not None else 80
    except ValueError:
        raise ValueError('Public origin must be an http://localhost or http://127.0.0.1 origin.') from None
    if (parsed.scheme != 'http' or parsed.hostname not in ('localhost', '127.0.0.1')
            or parsed.username is not None or parsed.password is not None
            or origin != f'http://{parsed.netloc}' or not 1 <= port <= 65535
            or parsed.netloc not in (parsed.hostname, f'{parsed.hostname}:{port}')):
        raise ValueError('Public origin must be an http://localhost or http://127.0.0.1 origin without a path.')
    suffix = '' if port == 80 else f':{port}'
    hosts = {f'127.0.0.1{suffix}', f'localhost{suffix}'}
    if port == 80:
        hosts.update(('127.0.0.1:80', 'localhost:80'))
    return hosts


class RecoveryHTTPServer(ThreadingHTTPServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, address, service, *, public_origin=None):
        public_hosts = loopback_origin_hosts(public_origin) if public_origin is not None else None
        if address[0] != '127.0.0.1' and not (address[0] == '0.0.0.0' and public_hosts):
            raise ValueError('Non-loopback listening requires 0.0.0.0 and an explicit loopback public origin for container use.')
        self.service = service
        self.slots = threading.BoundedSemaphore(8)
        self.connections = set()
        self.connections_lock = threading.Lock()
        super().__init__(address, Handler)
        self.allowed_hosts = public_hosts or {f'127.0.0.1:{self.server_port}', f'localhost:{self.server_port}'}

    def process_request(self, request, client_address):
        request.settimeout(15)
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        with self.connections_lock:
            self.connections.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.connections_lock:
                self.connections.discard(request)
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.connections_lock:
                self.connections.discard(request)
            self.slots.release()

    def server_close(self):
        # A client that slowly trickles an upload must not prevent shutdown
        # indefinitely by keeping its per-read timeout alive.
        with self.connections_lock:
            connections = list(self.connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'
    server_version = 'GoProRecoveryFoundation/1'

    def log_message(self, format, *args):
        pass  # Do not log uploaded names or request bodies by default.

    def _json(self, status, value, allow=None):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        if allow is not None:
            self.send_header('Allow', allow)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def _csp(self):
        connect_sources = "'self'"
        dsn = os.environ.get('GOPRO_SENTRY_WEB_DSN')
        if self.server.service.web_reporting_configured():
            parsed = urlsplit(dsn)
            hostname = parsed.hostname or ''
            if re.fullmatch(r'[A-Za-z0-9.:-]+', hostname):
                host = '[' + hostname + ']' if ':' in hostname else hostname
                port = f':{parsed.port}' if parsed.port else ''
                connect_sources += f' {parsed.scheme}://{host}{port}'
        return ("default-src 'none'; script-src 'self'; style-src 'self'; "
                f"connect-src {connect_sources}; img-src 'self'; base-uri 'none'; "
                "form-action 'self'; frame-ancestors 'none'")

    def _static(self, parsed):
        asset = UI_ASSETS.get(parsed.path)
        if asset is None:
            return False
        if parsed.query:
            raise APIError(400, 'Static UI routes take no query parameters.')
        if self.command not in ('GET', 'HEAD'):
            raise APIError(405, 'Static UI assets support GET and HEAD only.', 'GET, HEAD')
        filename, content_type = asset
        path = UI_ROOT / filename
        if not path.is_file() or path.is_symlink():
            raise APIError(404, 'UI asset is not available.')
        with path.open('rb') as source:
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Content-Security-Policy', self._csp())
            self.send_header('Referrer-Policy', 'no-referrer')
            self.end_headers()
            if self.command != 'HEAD':
                shutil.copyfileobj(source, self.wfile, 65536)
        return True

    def _acknowledgments(self, parsed):
        if parsed.path != '/acknowledgments.txt':
            return False
        if parsed.query:
            raise APIError(400, 'Acknowledgments take no query parameters.')
        if self.command not in ('GET', 'HEAD'):
            raise APIError(405, 'Acknowledgments support GET and HEAD only.', 'GET, HEAD')
        # Fixed public documents only. Never interpret request data as a path.
        documents = (Path(__file__).with_name('WEB_NOTICES.txt'), ROOT / 'LICENSE')
        if any(not path.is_file() or path.is_symlink() for path in documents):
            raise APIError(404, 'Application license or web notices are not available.')
        data = (documents[0].read_text() + '\n\n===== Application license =====\n\n' +
                documents[1].read_text()).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', self._csp())
        self.send_header('Referrer-Policy', 'no-referrer')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)
        return True

    def _guard(self):
        if len(self.path) > 4096 or sum(len(k) + len(v) for k, v in self.headers.items()) > 16384 or len(self.headers) > 32:
            raise APIError(431, 'Request headers or target exceed the configured limit.')
        if not self.path.startswith('/') or self.path.startswith('//') or '#' in self.path:
            raise APIError(400, 'Expected an origin-form request target.')
        if len(self.headers.get_all('Host', [])) != 1 or self.headers['Host'] not in self.server.allowed_hosts:
            raise APIError(403, 'Host is not the loopback service origin.')
        if len(self.headers.get_all('Origin', [])) > 1:
            raise APIError(403, 'Multiple origins are not permitted.')
        origin = self.headers.get('Origin')
        if origin is not None and origin != 'http://' + self.headers['Host']:
            raise APIError(403, 'Cross-origin requests are not permitted.')
        if self.headers.get('Sec-Fetch-Site') not in (None, 'same-origin', 'none'):
            raise APIError(403, 'Cross-site requests are not permitted.')
        if self.headers.get('Transfer-Encoding') is not None:
            raise APIError(400, 'Chunked transfer encoding is not supported.')

    def _length(self, maximum):
        values = self.headers.get_all('Content-Length', [])
        if len(values) != 1 or not re.fullmatch('[0-9]{1,12}', values[0]):
            raise APIError(411, 'Exactly one valid Content-Length is required.')
        value = int(values[0])
        if value > maximum:
            raise APIError(413, 'Request body exceeds the configured limit.')
        return value

    def _route(self):
        self._guard()
        parsed = urlsplit(self.path)
        service = self.server.service
        if self._static(parsed):
            return
        if self._acknowledgments(parsed):
            return
        if parsed.path == '/api/usage':
            if parsed.query or self.command != 'POST':
                raise APIError(405, 'Usage events support POST only.', 'POST')
            length = self._length(1024)
            data = self.rfile.read(length)
            if len(data) != length:
                raise APIError(400, 'Incomplete usage event.')
            try:
                value = json.loads(data)
            except (ValueError, UnicodeError):
                raise APIError(400, 'Invalid usage event.') from None
            return self._json(200, service.record_ui_usage(value))
        if parsed.path == '/api/reporting':
            if parsed.query:
                raise APIError(400, 'Unexpected query parameters.')
            if self.command in ('GET', 'HEAD'):
                return self._json(200, service.reporting_status())
            if self.command == 'POST':
                length = self._length(1024)
                data = self.rfile.read(length)
                if len(data) != length:
                    raise APIError(400, 'Incomplete request body.')
                try:
                    value = json.loads(data)
                except (ValueError, UnicodeError):
                    raise APIError(400, 'Invalid reporting preference.') from None
                if not isinstance(value, dict) or len(value) != 1 or any(type(v) is not bool for v in value.values()):
                    raise APIError(400, 'Expected one boolean reporting preference.')
                if set(value) == {'enabled'}:
                    return self._json(200, service.set_reporting_enabled(value['enabled']))
                if set(value) == {'usage_enabled'}:
                    return self._json(200, service.set_reporting_preferences(usage=value['usage_enabled']))
                if set(value) == {'consent'}:
                    return self._json(200, service.set_reporting_preferences(consent=value['consent']))
                raise APIError(400, 'Unexpected reporting preference.')
            raise APIError(405, 'Reporting preferences support GET, HEAD and POST only.', 'GET, HEAD, POST')
        if parsed.path in ('/api/recoveries/discard', '/api/recoveries/discard-finished'):
            if parsed.query:
                raise APIError(400, 'Unexpected query parameters.')
            if self.command != 'POST':
                raise APIError(405, 'Recovery cleanup supports POST only.', 'POST')
            if parsed.path.endswith('/discard-finished'):
                self._length(0)
                return self._json(200, service.discard_recoveries(finished=True))
            length = self._length(16384)
            data = self.rfile.read(length)
            if len(data) != length:
                raise APIError(400, 'Incomplete request body.')
            try:
                value = json.loads(data)
            except (ValueError, UnicodeError):
                raise APIError(400, 'Invalid JSON request.') from None
            return self._json(200, service.discard_recoveries(value))
        if parsed.path == '/api/storage':
            if parsed.query:
                raise APIError(400, 'Unexpected query parameters.')
            if self.command not in ('GET', 'HEAD'):
                raise APIError(405, 'Storage status supports GET and HEAD only.', 'GET, HEAD')
            return self._json(200, service.storage_snapshot())
        if parsed.path in ('/api/uploads/discard', '/api/uploads/discard-unused'):
            if parsed.query:
                raise APIError(400, 'Unexpected query parameters.')
            if self.command != 'POST':
                raise APIError(405, 'Upload cleanup supports POST only.', 'POST')
            if parsed.path.endswith('/discard-unused'):
                self._length(0)
                return self._json(200, service.discard_uploads(unused=True))
            length = self._length(8192)
            data = self.rfile.read(length)
            if len(data) != length:
                raise APIError(400, 'Incomplete request body.')
            try:
                value = json.loads(data)
            except (ValueError, UnicodeError):
                raise APIError(400, 'Invalid JSON request.') from None
            return self._json(200, service.discard_uploads(value))
        if self.command in ('GET', 'HEAD') and parsed.path in ('/api/uploads', '/api/jobs', '/api/batches'):
            raise APIError(405, 'This API route supports POST only.', 'POST')
        if self.command == 'POST' and parsed.path == '/api/uploads':
            values = parse_qs(parsed.query, max_num_fields=4)
            if set(values) != {'role', 'name'} or any(len(v) != 1 for v in values.values()):
                raise APIError(400, 'Upload requires one role and filename.')
            length = self._length(service.config.max_upload)
            return self._json(201, service.upload(values['role'][0], values['name'][0], length, self.rfile))
        if self.command == 'POST' and parsed.path in ('/api/jobs', '/api/batches') and not parsed.query:
            length = self._length(32768 if parsed.path == '/api/batches' else 8192)
            data = self.rfile.read(length)
            if len(data) != length:
                raise APIError(400, 'Incomplete request body.')
            try:
                value = json.loads(data)
            except (ValueError, UnicodeError):
                raise APIError(400, 'Invalid JSON request.') from None
            return self._json(202, service.submit_batch(value) if parsed.path == '/api/batches' else service.submit(value))
        if self.command in ('GET', 'HEAD') and parsed.path == '/api/version' and not parsed.query:
            return self._json(200, {'version': 1, 'service': 'gopro-recovery-foundation',
                                   'max_upload_bytes': service.config.max_upload, 'concurrency': 1,
                                   'max_batch_clips': 32})
        batch = re.fullmatch(r'/api/batches/([0-9a-f]{32})(?:/(cancel-current|stop))?', parsed.path)
        if batch:
            identifier, action = batch.groups()
            if parsed.query:
                raise APIError(400, 'Unexpected query parameters.')
            if self.command in ('GET', 'HEAD') and action is None:
                return self._json(200, service.batch_snapshot(identifier))
            if self.command == 'POST' and action is not None:
                if action == 'stop':
                    self._length(0)
                    return self._json(200, service.cancel_batch(identifier, stop=True))
                length = self._length(128)
                try:
                    value = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeError):
                    raise APIError(400, 'Expected the current job_id.') from None
                if not isinstance(value, dict) or set(value) != {'job_id'} or not isinstance(value['job_id'], str):
                    raise APIError(400, 'Expected the current job_id.')
                return self._json(200, service.cancel_batch(identifier, job_id=value['job_id']))
            raise APIError(405, 'Method is not supported for this route.', 'POST' if action else 'GET, HEAD')
        match = re.fullmatch(r'/api/jobs/([0-9a-f]{32})(?:/(events|cancel|result))?', parsed.path)
        if not match:
            raise APIError(404, 'Unknown route.')
        identifier, action = match.groups()
        if self.command in ('GET', 'HEAD') and action == 'events':
            query = parse_qs(parsed.query, max_num_fields=2)
            if set(query) - {'after'} or any(len(v) != 1 for v in query.values()):
                raise APIError(400, 'Expected an optional after sequence.')
            after = query.get('after', ['0'])[0]
            if not re.fullmatch(r'[0-9]{1,16}', after):
                raise APIError(400, 'Invalid event sequence.')
            return self._json(200, service.events(identifier, int(after)))
        if parsed.query:
            raise APIError(400, 'Unexpected query parameters.')
        if self.command in ('GET', 'HEAD') and action is None:
            return self._json(200, service.snapshot(identifier))
        if self.command == 'POST' and action == 'cancel':
            if self._length(0) != 0:
                raise APIError(400, 'Cancellation takes an empty body.')
            return self._json(200, service.cancel(identifier))
        if self.command in ('GET', 'HEAD') and action == 'result':
            # Serialize only access validation/open with explicit cleanup.
            # Once open, the descriptor remains readable if cleanup unlinks
            # the server copy; do not hold the service lock during transfer.
            with service.lock:
                path, name = service.result(identifier)
                source = path.open('rb')
            # Use an ASCII fallback plus RFC 5987 filename for Unicode input names.
            from urllib.parse import quote
            with source:
                self.send_response(200)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
                self.send_header('Content-Disposition', "attachment; filename=\"recovered.MP4\"; filename*=UTF-8''" + quote(name))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                if self.command != 'HEAD':
                    shutil.copyfileobj(source, self.wfile, 65536)
            return
        raise APIError(405, 'Method is not supported for this route.',
                       'POST' if action == 'cancel' else 'GET, HEAD')

    def _handle(self):
        self.close_connection = True
        try:
            self._route()
        except APIError as exc:
            try:
                self._json(exc.status, {'error': exc.message}, allow=exc.allow)
            except (TimeoutError, ConnectionError):
                pass
        except (TimeoutError, ConnectionError, BrokenPipeError):
            pass
        except (ValueError, UnicodeError):
            self._json(400, {'error': 'Malformed request.'})
        except (OSError, sqlite3.Error) as exc:
            sentry_reporting.capture_exception(exc)
            self._json(500, {'error': 'Storage or service operation failed.'})
        except Exception as exc:
            sentry_reporting.capture_exception(exc)
            self._json(500, {'error': 'Storage or service operation failed.'})

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--listen', choices=('127.0.0.1', '0.0.0.0'), default='127.0.0.1',
                        help='Use 0.0.0.0 only inside a container published on host localhost.')
    parser.add_argument('--public-origin', help='Loopback browser origin, required for container listening/port mapping.')
    parser.add_argument('--ffmpeg', default=shutil.which('ffmpeg'))
    parser.add_argument('--ffprobe', default=shutil.which('ffprobe'))
    parser.add_argument('--max-upload-bytes', type=int, default=20 * 1024**3)
    parser.add_argument('--max-storage-bytes', type=int, default=50 * 1024**3)
    args = parser.parse_args()
    if os.name != 'posix':
        parser.error('The foundation currently supports macOS/Linux only.')
    for name in ('ffmpeg', 'ffprobe'):
        value = getattr(args, name)
        if not value or not Path(value).is_file() or not os.access(value, os.X_OK):
            parser.error(f'Provide an executable --{name} path.')
        setattr(args, name, str(Path(value).resolve()))
    if args.max_upload_bytes < 1 or args.max_storage_bytes < 1:
        parser.error('Storage limits must be positive.')
    if args.listen != '127.0.0.1' and not args.public_origin:
        parser.error('Container listening requires --public-origin with a loopback browser origin.')
    if args.public_origin:
        try:
            loopback_origin_hosts(args.public_origin)
        except ValueError as exc:
            parser.error(str(exc))
    try:
        service = RecoveryService(Config(args.data_dir, args.ffmpeg, args.ffprobe,
                                  max_upload=args.max_upload_bytes, max_storage=args.max_storage_bytes))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    server = RecoveryHTTPServer((args.listen, args.port), service, public_origin=args.public_origin)

    def stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    origin = args.public_origin or f'http://127.0.0.1:{server.server_port}'
    print(f'Recovery application: {origin}/', flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        service.close()


if __name__ == '__main__':
    main()
