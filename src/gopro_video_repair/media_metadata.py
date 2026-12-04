"""Bounded GoPro recording metadata and HiLight container support."""
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import struct


@dataclass(frozen=True)
class RecordingFormat:
    dimensions: tuple[int, int] | None
    rate: Fraction | None


def _metadata_boxes(source, start, end, parents=(), budget=None, target=b'GPMF'):
    if budget is None:
        budget = [4096]
    while start + 8 <= end and budget[0]:
        budget[0] -= 1
        source.seek(start)
        header = source.read(8)
        if len(header) != 8:
            return
        size, kind = struct.unpack('>I4s', header)
        width = 8
        if size == 1:
            extended = source.read(8)
            if len(extended) != 8:
                return
            size = struct.unpack('>Q', extended)[0]
            width = 16
        if size == 0:
            size = end - start
        if size < width or start + size > end:
            return
        child = parents + (kind,)
        if child in ((b'moov',), (b'moov', b'udta')):
            yield from _metadata_boxes(source, start + width, start + size, child, budget, target)
        elif child == (b'moov', b'udta', target) and size - width <= 1024**2:
            source.seek(start + width)
            yield source.read(size - width)
        start += size


def _format_values(data, found, depth=0, budget=None):
    if budget is None:
        budget = [10000]
    if depth > 8:
        return False
    cursor = 0
    while cursor < len(data):
        if len(data) - cursor < 8:
            return not any(data[cursor:])
        if not budget[0]:
            return False
        budget[0] -= 1
        key, kind, size, count = struct.unpack_from('>4scBH', data, cursor)
        if key == b'\x00'*4:
            return not any(data[cursor:])
        length = size * count
        stop = cursor + 8 + length
        padded = cursor + 8 + ((length + 3) & ~3)
        if stop > len(data) or padded > len(data):
            return False
        payload = data[cursor + 8:stop]
        if kind == b'\x00':
            if not _format_values(payload, found, depth + 1, budget):
                return False
        elif key in (b'VRES', b'VFPS') and kind == b'L' and size == 4 and count == 2:
            pair = struct.unpack('>II', payload)
            if all(pair):
                found[key].add(pair)
        cursor = padded
    return True


def recording_format(path: Path) -> RecordingFormat | None:
    """Never treat a bare VRES/VFPS byte match inside media as metadata.

    Missing, truncated, oversized, malformed or conflicting metadata provides
    no independent evidence. Only resolution/rate are returned; sensor payloads
    are neither logged nor returned.
    """
    found = {b'VRES': set(), b'VFPS': set()}
    with path.open('rb') as source:
        end = source.seek(0, 2)
        source.seek(0)
        header = source.read(8)
        if len(header) != 8 or header[4:] != b'ftyp':
            return None
        for payload in _metadata_boxes(source, 0, end):
            if not _format_values(payload, found):
                return None
    if any(len(values) > 1 for values in found.values()):
        return None
    dimensions = next(iter(found[b'VRES']), None)
    rate = next(iter(found[b'VFPS']), None)
    if dimensions is None and rate is None:
        return None
    return RecordingFormat(dimensions, Fraction(*rate) if rate else None)


def hilights(path: Path) -> tuple[int, ...] | None:
    """Return HMMT milliseconds; None means unavailable, () means no tags.

    Accept the compact representation or the camera's zero-padded reservation
    for 100 entries. Never scan media for apparent HMMT byte patterns.
    """
    found = set()
    with path.open('rb') as source:
        end = source.seek(0, 2)
        source.seek(0)
        if source.read(8)[4:] != b'ftyp':
            return None
        for payload in _metadata_boxes(source, 0, end, target=b'HMMT'):
            if len(payload) < 4 or len(payload) > 404:
                return None
            count = struct.unpack_from('>I', payload)[0]
            used = 4 + count * 4
            if count > 100 or used > len(payload) or any(payload[used:]):
                return None
            values = struct.unpack_from(f'>{count}I', payload, 4)
            if tuple(sorted(values)) != values:
                return None
            found.add(values)
    return next(iter(found)) if len(found) == 1 else None


def trim_hilights(values, start: Fraction, duration: Fraction) -> tuple[int, ...]:
    """Rebase in-range tags, rounding to the nearest representable millisecond."""
    last_ms = (duration * 1000).__ceil__() - 1
    return tuple(min(last_ms, int((Fraction(value, 1000) - start) * 1000 + Fraction(1, 2)))
                 for value in values if start <= Fraction(value, 1000) < start + duration)


def _box(kind, payload):
    return struct.pack('>I4s', len(payload) + 8, kind) + payload


def _children(data):
    cursor = 0
    while cursor < len(data):
        if cursor + 8 > len(data):
            raise ValueError('Incomplete output MP4 box')
        size, kind = struct.unpack_from('>I4s', data, cursor)
        width = 8
        if size == 1:
            if cursor + 16 > len(data):
                raise ValueError('Incomplete extended output MP4 box')
            size = struct.unpack_from('>Q', data, cursor + 8)[0]
            width = 16
        elif size == 0:
            size = len(data) - cursor
        if size < width or cursor + size > len(data):
            raise ValueError('Invalid output MP4 box size')
        yield kind, data[cursor + width:cursor + size], data[cursor:cursor + size]
        cursor += size


def _tagged_movie(data, tags, delta, boundary, parents=()):
    result = []
    has_udta = False
    for kind, payload, original in _children(data):
        if kind in (b'trak', b'mdia', b'minf', b'stbl'):
            result.append(_box(kind, _tagged_movie(payload, tags, delta, boundary, parents + (kind,))))
        elif kind == b'udta' and not parents:
            has_udta = True
            kept = b''.join(raw for key, _, raw in _children(payload) if key != b'HMMT')
            result.append(_box(kind, kept + tags))
        elif kind in (b'stco', b'co64') and parents == (b'trak', b'mdia', b'minf', b'stbl'):
            width, code = (4, 'I') if kind == b'stco' else (8, 'Q')
            if len(payload) < 8:
                raise ValueError('Incomplete output chunk offsets')
            count = struct.unpack_from('>I', payload, 4)[0]
            if len(payload) != 8 + count * width:
                raise ValueError('Invalid output chunk offsets')
            offsets = [value + delta if value >= boundary else value
                       for (value,) in struct.iter_unpack('>' + code, payload[8:])]
            # A moov expansion can push a 32-bit offset across the 4 GiB limit.
            if kind == b'stco' and any(value > 0xffffffff for value in offsets):
                kind, code = b'co64', 'Q'
            result.append(_box(kind, payload[:8] + b''.join(struct.pack('>' + code, value) for value in offsets)))
        else:
            result.append(original)
    if not parents and not has_udta:
        result.append(_box(b'udta', tags))
    return b''.join(result)


def write_hilights(path: Path, values: tuple[int, ...]) -> None:
    """Edit only an unpublished, locally muxed output; retain faststart offsets.

    Build/validate the movie first, then shift the following bytes backwards in
    bounded chunks. No additional full-size copy or changes to media payloads.
    Failures after editing must prevent publication of this private staging file.
    """
    if not values:
        return
    if len(values) > 100 or any(not 0 <= value <= 0xffffffff for value in values):
        raise ValueError('Invalid output HiLight tags')
    # Match the camera layout, including its reserved 100 timestamp slots.
    tags = _box(b'HMMT', struct.pack('>I', len(values)) +
                struct.pack(f'>{len(values)}I', *values) + bytes((100 - len(values)) * 4))
    with path.open('r+b') as stream:
        end = stream.seek(0, 2)
        cursor, movie = 0, None
        while cursor + 8 <= end:
            stream.seek(cursor)
            size, kind = struct.unpack('>I4s', stream.read(8))
            width = 8
            if size == 1:
                size = struct.unpack('>Q', stream.read(8))[0]
                width = 16
            elif size == 0:
                size = end - cursor
            if size < width or cursor + size > end:
                raise ValueError('Invalid muxed output MP4')
            if kind == b'moov':
                if movie is not None or size > 64 * 1024**2:
                    raise ValueError('Unsupported muxed output movie')
                movie = (cursor, size, stream.read(size - width))
            cursor += size
        if movie is None or cursor != end:
            raise ValueError('Missing or incomplete muxed output movie')
        start, old_size, payload = movie
        boundary = start + old_size
        delta = 0
        for _ in range(32):
            replacement = _box(b'moov', _tagged_movie(payload, tags, delta, boundary))
            new_delta = len(replacement) - old_size
            if delta == new_delta:
                break
            delta = new_delta
        else:
            raise ValueError('Could not stabilize output chunk offsets')
        if delta <= 0:
            raise ValueError('Unexpected output movie layout')
        stream.truncate(end + delta)
        cursor = end
        while cursor > boundary:
            count = min(1024**2, cursor - boundary)
            stream.seek(cursor - count)
            chunk = stream.read(count)
            if len(chunk) != count:
                raise OSError('Incomplete staged output read')
            stream.seek(cursor - count + delta)
            stream.write(chunk)
            cursor -= count
        stream.seek(start)
        stream.write(replacement)
    if hilights(path) != values:
        raise ValueError('Output HiLight verification failed')
