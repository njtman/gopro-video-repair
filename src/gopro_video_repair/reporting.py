"""Opt-in, privacy-filtered host reporting; workers have no reporting client."""
from __future__ import annotations

import importlib.util
import threading
import uuid
import re
from urllib.parse import urlsplit

from gopro_video_repair.application import application_metadata
from gopro_video_repair.usage import permitted

_lock = threading.RLock()
_enabled = threading.Event()
_client_ready = False
_sdk = None
_usage_enabled = threading.Event()
_generation = 0
_configuration = None


def valid_dsn(value: str | None) -> bool:
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme == 'https' and bool(parsed.hostname)
                and (parsed.port is None or 1 <= parsed.port <= 65535)
                and bool(parsed.username) and bool(parsed.path.strip('/'))
                and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def sdk_available() -> bool:
    return importlib.util.find_spec('sentry_sdk') is not None


def _sanitize(event, component):
    if not _enabled.is_set():
        return None
    # Keep exception type and function/line frames for debugging, but scrub any
    # exception text and all data that can contain a local file or video detail.
    worker_failure = event.get('message') == 'Recovery worker exited unexpectedly'
    event['message'] = ('Recovery worker exited unexpectedly' if worker_failure
                        else 'Unexpected recovery application exception')
    event.pop('logentry', None)
    event.pop('debug_meta', None)
    event.pop('culprit', None)
    event.pop('modules', None)
    event.pop('attachments', None)
    event.pop('threads', None)
    event.pop('stacktrace', None)
    exception = event.get('exception') or {}
    for value in exception.get('values') or []:
        value['value'] = 'Details removed for privacy'
        value.pop('mechanism', None)
        stacktrace = value.get('stacktrace') or {}
        for frame in stacktrace.get('frames') or []:
            for key in ('filename', 'abs_path', 'module', 'package', 'vars',
                        'pre_context', 'context_line', 'post_context'):
                frame.pop(key, None)
        value['stacktrace'] = stacktrace
    event['exception'] = exception
    event['user'] = None
    event['request'] = None
    event['server_name'] = None
    event['transaction'] = None
    event['breadcrumbs'] = {'values': []}
    event['contexts'] = {}
    event['extra'] = {}
    event['tags'] = {'component': 'python-worker' if worker_failure else component}
    event['level'] = 'error'
    return event


def configure(dsn: str | None, enabled: bool, component: str, usage_enabled: bool = False) -> bool:
    """Independent opt-ins share one existing SDK, with all other telemetry denied."""
    global _client_ready, _sdk, _generation, _configuration
    enabled = bool(enabled and valid_dsn(dsn))
    usage_enabled = bool(usage_enabled and valid_dsn(dsn))
    with _lock:
        configuration = (dsn, enabled, component, usage_enabled)
        if configuration == _configuration and _client_ready:
            return enabled or usage_enabled
        # Invalidate old SDK batches before changing consent or replacing clients.
        _generation += 1
        generation = _generation
        _enabled.clear()
        _usage_enabled.clear()
        _configuration = configuration
        if not enabled and not usage_enabled:
            return False
        try:
            import sentry_sdk
            from sentry_sdk.transport import HttpTransport
            _sdk = sentry_sdk

            class ConsentTransport(HttpTransport):
                def capture_envelope(self, envelope):
                    if generation != _generation:
                        return
                    envelope.items = [item for item in envelope.items
                                      if ((item.headers.get('type') == 'event' and _enabled.is_set())
                                          or (item.headers.get('type') == 'trace_metric' and _usage_enabled.is_set()))]
                    if envelope.items:
                        super().capture_envelope(envelope)

            if _client_ready:
                sentry_sdk.get_client().close(timeout=0)
            sentry_sdk.init(
                dsn=dsn, **application_metadata(), transport=ConsentTransport,
                transport_queue_size=32, default_integrations=False,
                send_default_pii=False, include_local_variables=False,
                max_breadcrumbs=0, auto_session_tracking=False,
                send_client_reports=False, traces_sample_rate=0.0,
                before_send=lambda event, hint: _sanitize(event, component),
                before_send_metric=lambda metric, hint: _sanitize_metric(metric, component),
                before_send_log=lambda log, hint: None,
            )
            _client_ready = True
            if enabled:
                _enabled.set()
            if usage_enabled:
                _usage_enabled.set()
            return True
        except Exception:
            _enabled.clear()
            _usage_enabled.clear()
            return False


def _sanitize_metric(metric, component):
    if not _usage_enabled.is_set():
        return None
    fields = metric.get('attributes') or {}
    # SDK attributes may contain device details; reconstruct only catalog fields.
    name = metric.get('name')
    from gopro_video_repair.usage import CATALOG
    allowed = CATALOG['metrics'].get(name, [])
    attributes = {key: fields[key] for key in allowed if key in fields}
    if not permitted(name, attributes) or metric.get('type') != 'counter' or metric.get('value') != 1:
        return None
    metadata = application_metadata()
    attributes.update(platform='web', schema_version=1, **metadata)
    attributes.update({'sentry.environment': metadata['environment'], 'sentry.release': metadata['release'], 'sentry.sdk.name': 'sentry.python'})
    version = fields.get('sentry.sdk.version')
    if isinstance(version, str) and re.fullmatch(r'[0-9][A-Za-z0-9.+-]{0,31}', version):
        attributes['sentry.sdk.version'] = version
    metric['attributes'] = attributes
    metric['trace_id'] = uuid.uuid4().hex
    metric['span_id'] = None
    return metric


def capture_usage(name, attributes):
    if not _usage_enabled.is_set() or _sdk is None or not permitted(name, attributes):
        return
    try:
        _sdk.metrics.count(name, 1, attributes=attributes)
    except Exception:
        pass  # Analytics must never affect recovery.


def capture_worker_failure() -> None:
    """Only a fixed summary crosses the worker reporting boundary."""
    with _lock:
        if not _enabled.is_set() or _sdk is None:
            return
        try:
            _sdk.capture_event({'message': 'Recovery worker exited unexpectedly', 'level': 'error'})
        except Exception:
            pass


def capture_exception(error: BaseException) -> None:
    if not _enabled.is_set() or _sdk is None:
        return
    try:
        _sdk.capture_exception(error)
    except Exception:
        pass
