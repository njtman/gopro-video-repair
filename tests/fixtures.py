"""Synthetic descriptor-backed fixtures shared by host and container tests."""
import json
import struct


def make_telemetry_proxy(path, *, hilights=()):
    """Minimal MP4 with six valid synthetic DEVC/DVID GPMF packets, no GPS."""
    def box(kind, payload):
        return struct.pack('>I4s', 8 + len(payload), kind) + payload

    def full(kind, payload, flags=0):
        return box(kind, struct.pack('>I', flags) + payload)

    matrix = struct.pack('>9I', 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    packet = b'DEVC' + struct.pack('>BBH', 0, 1, 12)
    packet += b'DVID' + struct.pack('>BBHI', ord('L'), 4, 1, 1)
    ftyp = box(b'ftyp', b'isom' + struct.pack('>I', 0) + b'isommp42')
    mdat = box(b'mdat', packet * 6)
    mvhd = full(b'mvhd', struct.pack('>4I', 0, 0, 1000, 6000) +
                struct.pack('>IH', 0x10000, 0x100) + bytes(10) + matrix + bytes(24) + struct.pack('>I', 2))
    tkhd = full(b'tkhd', struct.pack('>5I', 0, 0, 1, 0, 6000) + bytes(16) + matrix + bytes(8), 7)
    mdhd = full(b'mdhd', struct.pack('>4I2H', 0, 0, 1000, 6000, 0x55c4, 0))
    hdlr = full(b'hdlr', bytes(4) + b'meta' + bytes(12) + b'GoPro MET\0')
    dinf = box(b'dinf', full(b'dref', struct.pack('>I', 1) + full(b'url ', b'', 1)))
    stbl = box(b'stbl',
               full(b'stsd', struct.pack('>I', 1) + box(b'gpmd', bytes(6) + struct.pack('>H', 1))) +
               full(b'stts', struct.pack('>3I', 1, 6, 1000)) +
               full(b'stsc', struct.pack('>4I', 1, 1, 6, 1)) +
               full(b'stsz', struct.pack('>2I', len(packet), 6)) +
               full(b'stco', struct.pack('>2I', 1, len(ftyp) + 8)))
    minf = box(b'minf', full(b'nmhd', b'') + dinf + stbl)
    trak = box(b'trak', tkhd + box(b'mdia', mdhd + hdlr + minf))
    user = (box(b'udta', box(b'HMMT', struct.pack('>I', len(hilights)) +
            struct.pack(f'>{len(hilights)}I', *hilights))) if hilights else b'')
    path.write_bytes(ftyp + mdat + box(b'moov', mvhd + trak + user) + box(b'free', bytes(1024)))


def make_fixture(directory, rate, run_command, *, seconds=3, size='320x180'):
    good = directory / 'good.MP4'
    run_command('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
        f'testsrc2=size={size}:rate={rate}', '-f', 'lavfi', '-i',
        'sine=frequency=1000:sample_rate=48000', '-t', str(seconds),
        '-c:v', 'libx265', '-preset', 'ultrafast', '-x265-params',
        'keyint=30:min-keyint=30:scenecut=0:bframes=0:pools=1:frame-threads=1',
        '-tag:v', 'hvc1', '-c:a', 'aac', '-b:a', '128k', '-ac', '2', str(good))
    report = json.loads(run_command('ffprobe', '-v', 'error', '-show_packets',
                            '-show_streams', '-of', 'json', str(good)).stdout)
    source = good.read_bytes()
    # Omit the initial video sample, as in the GoPro layout the utility
    # supports. Keep dependent frames until the next random-access frame.
    # Replace the container with GP descriptors and payloads (no moov).
    damaged = bytearray(b'synthetic damaged GoPro fixture\0')
    first_video = True
    video_count = 0
    for packet in report['packets']:
        video = packet['codec_type'] == 'video'
        if video and first_video:
            first_video = False
            continue
        size, pos = int(packet['size']), int(packet['pos'])
        payload = source[pos:pos + size]
        if video:
            assert 50 <= size <= 5_000_000
            kind = 1 if 'K' in packet['flags'] else 2
            header = bytes([0x47, 0x50, 0, kind])
            duration = int(packet['duration'])
            video_count += 1
        else:
            # AAC encoder flushing can produce tiny trailing packets;
            # these are outside the recovery utility's supported range.
            if not 100 <= size <= 2000:
                continue
            header, duration = b'GP\x04\x00', 1024
        damaged += header + struct.pack('>III', size, duration, 0) + payload
    assert video_count > 30
    (directory / 'GX000001.MP4').write_bytes(damaged)
    return video_count - 29
