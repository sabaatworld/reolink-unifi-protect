"""clock_sync trailers must carry evenly spaced, wall-clock-anchored times.

Protect uses the trailer after each FLV tag as that frame's timestamp. Arrival
time is bursty (ffmpeg hands tags over in batches), which gave audio frames
0 ms and 400 ms steps and broke browser live view.
"""

import io
import struct
import types

import pytest

from unifi import clock_sync
from unifi.clock_sync import TrailerClock

AUDIO_STEP = 0.032  # one AAC frame at 32 kHz


def burst_arrivals(count, step, batch, start=1.0):
    """(media, arrival) pairs where `batch` tags arrive at the same instant.

    A batch is released when its LAST tag is ready, like an encoder or a pipe
    that flushes several frames at once.
    """
    pairs = []
    for i in range(count):
        last_of_batch = (i // batch) * batch + batch - 1
        pairs.append((i * step, start + last_of_batch * step))
    return pairs


def test_burst_arrivals_keep_exact_media_spacing():
    clock = TrailerClock()
    pairs = burst_arrivals(400, AUDIO_STEP, batch=8)
    stamps = [clock.stamp(media, arrival) for media, arrival in pairs]

    arrival_steps = {round(b[1] - a[1], 6) for a, b in zip(pairs, pairs[1:])}
    assert arrival_steps == {0.0, round(8 * AUDIO_STEP, 6)}  # the broken input

    # Skip the first batch: the clock anchors on the first tag and settles on
    # the least-delayed tag at the end of that batch.
    steps = [b - a for a, b in zip(stamps[8:], stamps[9:])]
    assert all(abs(step - AUDIO_STEP) < 0.001 for step in steps)


def test_stamp_is_never_later_than_arrival():
    clock = TrailerClock()
    for media, arrival in burst_arrivals(400, AUDIO_STEP, batch=5):
        assert clock.stamp(media, arrival) <= arrival + 1e-9


def test_first_tag_is_stamped_with_its_arrival():
    assert TrailerClock().stamp(12.5, 0.25) == pytest.approx(0.25)


def test_slow_drift_is_followed_without_a_step():
    # Camera clock 200 ppm slow: every media second takes 1.0002 s to arrive.
    clock = TrailerClock()
    previous = None
    for i in range(int(3600 / AUDIO_STEP)):
        media = i * AUDIO_STEP
        arrival = 2.0 + media * 1.0002
        stamp = clock.stamp(media, arrival)
        assert arrival - stamp < 0.005  # stays tied to wall-clock
        if previous is not None:
            assert abs((stamp - previous) - AUDIO_STEP) < 0.0005
        previous = stamp


def test_fast_camera_clock_is_followed_too():
    clock = TrailerClock()
    for i in range(int(600 / AUDIO_STEP)):
        media = i * AUDIO_STEP
        arrival = 2.0 + media * 0.9998
        stamp = clock.stamp(media, arrival)
        assert 0 <= arrival - stamp < 0.005


def test_short_stall_does_not_move_the_timeline():
    clock = TrailerClock()
    before = clock.stamp(10.0, 11.0)
    # Next tag is 0.5 s late (network burst), below the re-anchor limit.
    late = clock.stamp(10.0 + AUDIO_STEP, 11.0 + AUDIO_STEP + 0.5)
    assert late - before == pytest.approx(AUDIO_STEP, abs=0.001)


def late_in_bursts(lateness, count=400):
    """Media times, and arrivals where every fifth group of ten tags is late."""
    media = [i * AUDIO_STEP for i in range(count)]
    late = [lateness if (i // 10) % 5 == 4 else 0.0 for i in range(count)]
    return media, [1.0 + m + extra for m, extra in zip(media, late)]


def test_late_delivery_does_not_move_the_timeline():
    # The doorbell's main stream arrives unevenly. Snapping to each late tag,
    # then back on the next punctual one, bunched 6% of its recorded audio and
    # left 73 jumps in one file.
    clock = TrailerClock()
    media, arrivals = late_in_bursts(0.7)
    stamps = [clock.stamp(m, a) for m, a in zip(media, arrivals)]

    steps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(abs(step - AUDIO_STEP) < 0.001 for step in steps)


def test_no_stamp_is_older_than_protect_accepts():
    # Protect discards a frame more than 1000 ms old, so a tag later than
    # MAX_BEHIND is stamped there; the timeline itself does not move.
    clock = TrailerClock()
    media, arrivals = late_in_bursts(1.2)
    stamps = [clock.stamp(m, a) for m, a in zip(media, arrivals)]

    assert max(a - s for a, s in zip(arrivals, stamps)) <= clock.MAX_BEHIND + 1e-9
    for m, arrived, stamp in zip(media, arrivals, stamps):
        if arrived == pytest.approx(1.0 + m):  # punctual
            assert stamp == pytest.approx(1.0 + m, abs=0.001)


def test_lasting_lateness_reanchors():
    # The source paused while its media time carried on: after REANCHOR_AFTER
    # of nothing but late tags, follow the wall-clock again.
    clock = TrailerClock()
    clock.stamp(10.0, 11.0)
    stamps = [clock.stamp(10.0 + i * 0.1, 14.0 + i * 0.1) for i in range(1, 60)]

    late = [round(14.0 + i * 0.1 - stamp, 2) for i, stamp in enumerate(stamps, 1)]
    assert late[0] == pytest.approx(clock.MAX_BEHIND)  # not moved yet
    assert late[-1] == pytest.approx(0.0, abs=0.01)
    assert max(late) <= clock.MAX_BEHIND


def test_timestamp_discontinuity_reanchors():
    clock = TrailerClock()
    clock.stamp(100.0, 101.0)
    # Media time restarts (new source / 32-bit wrap).
    assert clock.stamp(0.0, 101.05) == pytest.approx(101.05)
    assert clock.stamp(AUDIO_STEP, 101.05 + AUDIO_STEP) == pytest.approx(
        101.05 + AUDIO_STEP
    )


# --- end to end through main() -------------------------------------------


def flv_tag(tag_type, timestamp_ms, payload):
    size = len(payload)
    header = (
        bytes([tag_type])
        + size.to_bytes(3, "big")
        + (timestamp_ms & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(timestamp_ms >> 24) & 0xFF])
        + b"\0\0\0"
    )
    return header + payload + (11 + size).to_bytes(4, "big")


def run_main(monkeypatch, tags, times, wall=None):
    """Feed `tags` through clock_sync.main.

    `times` are the monotonic readings: one at start, then one per tag. The
    wall-clock is the latest of them, unless `wall` maps it to something else.
    """
    stream = b"FLV\x01\x05" + (9).to_bytes(4, "big") + (0).to_bytes(4, "big")
    stream += b"".join(tags)
    out = io.BytesIO()
    monkeypatch.setattr(
        clock_sync.sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stream))
    )
    monkeypatch.setattr(clock_sync.sys, "stdout", types.SimpleNamespace(buffer=out))
    ticks = iter(times)
    now = [times[0]]

    def monotonic():
        now[0] = next(ticks)
        return now[0]

    wall = wall or (lambda value: value)
    monkeypatch.setattr(clock_sync.time, "monotonic", monotonic)
    monkeypatch.setattr(clock_sync.time, "time", lambda: wall(now[0]))
    clock_sync.main(types.SimpleNamespace(write_timestamps=True))
    return out.getvalue()


def read_trailers(output, tags):
    """Return (clock_rate, ticks) of the trailer that follows each tag."""
    pos = 13  # 9-byte FLV header + PreviousTagSize0
    trailers = []
    for tag in tags:
        assert output[pos : pos + len(tag)] == tag
        pos += len(tag)
        trailer = output[pos : pos + 16]
        pos += 16
        assert trailer[0] == 0
        trailers.append(
            (int.from_bytes(trailer[1:4], "big"), struct.unpack(">Q", trailer[8:])[0])
        )
    assert pos == len(output)
    return trailers


def test_main_writes_media_spaced_trailers_for_bursts(monkeypatch):
    # Two batches of eight audio frames (32 ms apart in media time). Each batch
    # is handed over at one instant, when its last frame is ready.
    tags = [flv_tag(8, 1000 + i * 32, b"\xaf\x01" + bytes(20)) for i in range(16)]
    tags.append(flv_tag(9, 1512, b"\x17\x01" + bytes(50)))  # one video tag
    start = 1000.0
    elapsed = [2.0] * 8 + [2.256] * 8 + [2.288]
    out = run_main(monkeypatch, tags, [start] + [start + e for e in elapsed])

    trailers = read_trailers(out, tags)
    assert out[4] == 7  # custom FLV type bitmask is still written
    assert [rate for rate, _ in trailers] == [16000] * 16 + [90000]

    seconds = [ticks / rate for rate, ticks in trailers]
    # Nothing is stamped later than it arrived.
    assert all(stamp <= arrived + 1e-3 for stamp, arrived in zip(seconds, elapsed))
    # Once the clock has seen one whole batch, frames are spaced like the
    # media even though the second batch also arrived at a single instant.
    # (The old code gave all eight the same time, then jumped 256 ms.)
    steps = [b - a for a, b in zip(seconds[7:16], seconds[8:16])]
    assert len(steps) == 8
    assert all(abs(step - 0.032) < 0.001 for step in steps)
    # Video shares the audio timeline.
    assert seconds[16] - seconds[15] == pytest.approx(0.032, abs=0.001)


def test_main_still_injects_clock_sync_every_five_seconds(monkeypatch):
    tags = [flv_tag(8, 0, b"\xaf\x01"), flv_tag(8, 6000, b"\xaf\x01")]
    start = 50.0
    out = run_main(monkeypatch, tags, [start, start + 0.1, start + 6.1])
    assert out.count(b"onClockSync") == 1
    assert out.count(b"onMpma") == 1


# --- onClockSync marker ---------------------------------------------------


def amf_number(payload, key):
    """The AMF0 number stored under `key` in a script tag payload."""
    pos = payload.index(key.encode()) + len(key)
    assert payload[pos] == 0  # AMF0 number marker
    return struct.unpack(">d", payload[pos + 1 : pos + 9])[0]


def read_stream(output):
    """Every tag main() wrote, injected ones included, with its trailer.

    Returns dicts with `type`, `timestamp` (ms), `payload` and `seconds`
    (the trailer converted back to elapsed seconds).
    """
    pos = 13
    tags = []
    while pos < len(output):
        size = int.from_bytes(output[pos + 1 : pos + 4], "big")
        timestamp = int.from_bytes(
            output[pos + 7 : pos + 8] + output[pos + 4 : pos + 7], "big"
        )
        payload = output[pos + 11 : pos + 11 + size]
        pos += 11 + size + 4
        trailer = output[pos : pos + 16]
        pos += 16
        rate = int.from_bytes(trailer[1:4], "big")
        tags.append(
            {
                "type": output[pos - 16 - 4 - size - 11],
                "timestamp": timestamp,
                "payload": payload,
                "rate": rate,
                "seconds": struct.unpack(">Q", trailer[8:])[0] / rate,
            }
        )
    assert pos == len(output)
    return tags


def markers_with_their_tag(stream):
    """(onClockSync tag, the source tag it was injected in front of) pairs."""
    pairs = []
    for i, tag in enumerate(stream):
        if tag["type"] == 18 and b"onClockSync" in tag["payload"]:
            assert b"onMpma" in stream[i + 1]["payload"]
            pairs.append((tag, stream[i + 2]))
    return pairs


def audio_tags(count, step_ms=32):
    return [flv_tag(8, i * step_ms, b"\xaf\x01" + bytes(20)) for i in range(count)]


START = 1_700_000_000.0


def test_marker_wall_clock_matches_the_trailer_of_its_tag(monkeypatch):
    # 20 s of audio delivered in batches of eight frames.
    tags = audio_tags(625)
    arrivals = [arrival for _, arrival in burst_arrivals(625, AUDIO_STEP, batch=8)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) == 3
    for marker, tag in pairs:
        # streamClock must share the 16-byte trailer timeline (not raw media
        # timestamp): Protect derives each frame's wall-clock from
        # wallClock + (trailer_ms - streamClock), so any offset between them
        # shifts recorded/live video in time relative to EventSmartDetect.
        assert amf_number(marker["payload"], "streamClock") == pytest.approx(
            tag["seconds"] * 1000, abs=1.0
        )
        wall = amf_number(marker["payload"], "wallClock") / 1000
        # Same instant as the trailer Protect stores for that frame (trailers
        # are whole ticks of their clock, hence the tolerance).
        assert wall - START == pytest.approx(tag["seconds"], abs=0.0002)


def test_marker_stream_clock_matches_trailer_after_gop_burst(monkeypatch):
    # MediaMTX bursts ~2 s of buffered GOP in a few ms on RTSP connect,
    # driving TrailerClock's offset to ~-2 s. streamClock must still match
    # the trailer clock so Protect does not stamp frames 2 s in the past.
    tags = audio_tags(250)  # 8 s of 32 ms frames
    # First 64 frames (~2.048 s) arrive in 10 ms; the rest arrive in real time.
    arrivals = [0.001 + i * 0.00015 for i in range(64)]
    base = arrivals[-1]
    arrivals += [base + (i - 63) * AUDIO_STEP for i in range(64, 250)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) >= 1
    for marker, tag in pairs:
        sc = amf_number(marker["payload"], "streamClock")
        trailer_ms = tag["seconds"] * 1000
        assert sc == pytest.approx(trailer_ms, abs=1.0)
        # Raw media timestamp is ~2 s ahead of trailer_ms after the burst.
        assert tag["timestamp"] - trailer_ms > 1500


def test_marker_mapping_does_not_move_with_bursts(monkeypatch):
    # Batches of seven: 5 s of media never ends on a batch boundary, so each
    # marker sits at a different position inside its burst. With arrival time
    # as the wall-clock the mapping moved by up to a whole burst (224 ms).
    tags = audio_tags(1250)
    arrivals = [arrival for _, arrival in burst_arrivals(1250, AUDIO_STEP, batch=7)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) == 7
    offsets = [
        amf_number(m["payload"], "wallClock") - amf_number(m["payload"], "streamClock")
        for m, _ in pairs
    ]
    assert max(offsets) - min(offsets) < 1.0  # milliseconds


def test_marker_cadence_follows_media_time_not_arrival(monkeypatch):
    # 12 s of media arriving in 3 s of wall-clock (a backlog being flushed):
    # the wall-clock timer would have sent no marker at all.
    tags = audio_tags(375)
    arrivals = [1.0 + i * 0.008 for i in range(375)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert [tag["timestamp"] for _, tag in pairs] == [5024, 10048]


def test_marker_follows_camera_clock_drift(monkeypatch):
    # Ten minutes from a camera whose clock runs 200 ppm slow. A wall-clock
    # fixed at stream start would be 120 ms behind by the end.
    count = int(600 / AUDIO_STEP)
    tags = audio_tags(count)
    arrivals = [2.0 + i * AUDIO_STEP * 1.0002 for i in range(count)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) == 119
    for marker, tag in pairs:
        arrived = START + 2.0 + tag["timestamp"] / 1000 * 1.0002
        wall = amf_number(marker["payload"], "wallClock") / 1000
        assert -1e-6 <= arrived - wall < 0.005  # float rounding at 1.7e9


def test_stall_sends_a_marker_with_the_new_mapping_at_once(monkeypatch):
    # The source stalls for 3 s after 40 frames, then carries on. Once that
    # lateness has lasted REANCHOR_AFTER, the clock moves.
    tags = audio_tags(200)
    arrivals = [1.0 + i * AUDIO_STEP + (3.0 if i >= 40 else 0.0) for i in range(200)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    moved = 40 + 94  # the first frame 3 s after the first late one
    # Not due on cadence (4.3 s of media), sent because the clock jumped.
    assert [tag["timestamp"] for _, tag in pairs] == [moved * 32]
    marker, tag = pairs[0]
    wall = amf_number(marker["payload"], "wallClock") / 1000
    assert wall == pytest.approx(START + arrivals[moved], abs=0.0002)
    assert wall - START == pytest.approx(tag["seconds"], abs=0.0002)


def test_short_stall_sends_no_extra_marker(monkeypatch):
    tags = audio_tags(100)
    arrivals = [1.0 + i * AUDIO_STEP + (0.5 if i >= 63 else 0.0) for i in range(100)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])
    assert markers_with_their_tag(read_stream(out)) == []


def test_timestamp_restart_sends_a_marker_at_once(monkeypatch):
    tags = [flv_tag(8, 100_000 + i * 32, b"\xaf\x01") for i in range(10)]
    tags += [flv_tag(8, i * 32, b"\xaf\x01") for i in range(10)]
    arrivals = [1.0 + i * AUDIO_STEP for i in range(20)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert [tag["timestamp"] for _, tag in pairs] == [0]
    marker, _ = pairs[0]
    wall = amf_number(marker["payload"], "wallClock") / 1000
    assert wall == pytest.approx(START + arrivals[10], abs=0.0002)


# --- Opus tags (FLV type 10) ------------------------------------------------


def test_project_reads_the_offset_without_moving_it():
    clock = TrailerClock()
    clock.stamp(0.0, 1.0)
    before = clock.stamp(0.064, 1.064)

    assert clock.project(5.0) == pytest.approx(6.0)
    # A later stamp delayed more than the offset behaves as if never projected.
    untouched = TrailerClock()
    untouched.stamp(0.0, 1.0)
    untouched.stamp(0.064, 1.064)
    assert clock.stamp(0.128, 1.5) == untouched.stamp(0.128, 1.5)
    assert before == pytest.approx(1.064)


def test_project_is_never_negative():
    clock = TrailerClock()
    clock.stamp(10.0, 0.5)

    assert clock.project(2.0) == 0.0


def test_opus_tags_get_the_48k_clock_and_leave_the_timeline_alone(monkeypatch):
    tags = [
        flv_tag(9, 0, b"\x17\x01" + bytes(20)),
        flv_tag(10, 16, b"\xb8" + bytes(159)),
        flv_tag(8, 32, b"\xaf\x01" + bytes(20)),
    ]
    start = 100.0
    out = run_main(monkeypatch, tags, [start, start + 1.0, start + 1.01, start + 1.04])

    stream = read_stream(out)
    assert [t["type"] for t in stream] == [9, 10, 8]
    assert out.count(bytes([0, 0, 187, 128])) == 1  # one 48 kHz trailer
    # video at media 0 arrived at 1.0 s, so Opus at 16 ms reads 1.016 s ...
    assert stream[1]["seconds"] == pytest.approx(1.016, abs=0.002)
    # ... and the AAC tag is stamped as if the Opus tag had never been there.
    assert stream[2]["seconds"] == pytest.approx(1.032, abs=0.002)


def opus_and_aac_as_ffmpeg_delivers_them(config=None, frames=120):
    """AAC every 64 ms; the Opus packets of each window arrive ahead of it.

    The first second arrives in one burst (the relay's buffered GOP), which
    pulls the trailer clock's offset down while Opus tags are being stamped.
    """
    tags, arrivals, opus_ms = [], [], 0
    if config:
        tags.append(flv_tag(8, 0, config))
        arrivals.append(0.2)
    for i in range(frames):
        aac_ms = i * 64
        arrival = 0.2 + i * 0.002 if i < 16 else 0.232 + (i - 16) * 0.064
        while opus_ms <= aac_ms + 120:  # well ahead of the AAC frame
            tags.append(flv_tag(10, opus_ms, b"\xb8" + bytes(159)))
            arrivals.append(arrival)
            opus_ms += 20
        tags.append(flv_tag(8, aac_ms, b"\xaf\x01" + bytes(20)))
        arrivals.append(arrival)
        tags.append(flv_tag(9, aac_ms + 70, b"\x17\x01" + bytes(20)))
        arrivals.append(arrival)
    return tags, arrivals


@pytest.mark.parametrize("config", [None, b"\xaf\x00\x14\x08"])
def test_audio_of_both_codecs_never_steps_backwards(monkeypatch, config):
    # Protect's media server treats AAC and Opus as one audio sequence and drops
    # the connection on any step back, in the trailer or in the tag timestamp.
    tags, arrivals = opus_and_aac_as_ffmpeg_delivers_them(config)
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    audio = [t for t in read_stream(out) if t["type"] in (8, 10)]
    for before, after in zip(audio, audio[1:]):
        assert after["timestamp"] >= before["timestamp"]
        assert after["seconds"] >= before["seconds"]
    opus = [t for t in audio if t["type"] == 10]
    sent = sum(1 for t in tags if t[0] == 10)
    assert len(opus) >= sent - 8  # only the tail waiting for AAC is missing
    # The packets still advance, they are not piled onto one instant.
    assert len({round(t["seconds"], 3) for t in opus[-40:]}) == 40


@pytest.mark.parametrize("instant", [0.005, 0.00508, 0.0123, 1.0 / 7])
def test_audio_stays_forward_when_many_tags_share_one_instant(monkeypatch, instant):
    # A burst can pin the trailer clock to one value for a while. The AAC and
    # Opus clocks tick at different rates, so equal times must not round apart.
    tags = [flv_tag(8, 0, b"\xaf\x00\x14\x08")]
    for i in range(40):
        tags += [flv_tag(10, i * 64 + j * 20, b"\xb8" + bytes(159)) for j in (0, 1, 2)]
        tags.append(flv_tag(8, i * 64 + 60, b"\xaf\x01" + bytes(20)))
    out = run_main(monkeypatch, tags, [START] + [START + instant] * len(tags))

    audio = [t for t in read_stream(out) if t["type"] in (8, 10)]
    assert len(audio) == len(tags)
    steps = [b["seconds"] - a["seconds"] for a, b in zip(audio, audio[1:])]
    assert min(steps) >= 0


@pytest.mark.parametrize("config", [None, b"\xaf\x00\x14\x08"])
def test_opus_does_not_change_the_aac_or_video_trailers(monkeypatch, config):
    tags, arrivals = opus_and_aac_as_ffmpeg_delivers_them(config)
    with_opus = read_stream(
        run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])
    )
    plain = [(t, a) for t, a in zip(tags, arrivals) if t[0] != 10]
    without = read_stream(
        run_main(
            monkeypatch,
            [t for t, _ in plain],
            [START] + [START + a for _, a in plain],
        )
    )

    def of(stream, kind):
        return [t for t in stream if t["type"] == kind]

    assert [(t["timestamp"], t["seconds"]) for t in of(with_opus, 9)] == [
        (t["timestamp"], t["seconds"]) for t in of(without, 9)
    ]
    # AAC is untouched too, except that it never steps back behind itself.
    latest = 0.0
    for merged, plain_tag in zip(of(with_opus, 8), of(without, 8), strict=True):
        latest = max(latest, plain_tag["seconds"])
        assert merged["timestamp"] == plain_tag["timestamp"]
        assert merged["seconds"] == pytest.approx(latest, abs=2 / 16000)


def aac_config(rate_index):
    """The AAC sequence header tag body: AAC LC, mono, at that rate index."""
    bits = (2 << 11) | (rate_index << 7) | (1 << 3)
    return b"\xaf\x00" + bits.to_bytes(2, "big")


@pytest.mark.parametrize("rate_index,rate", [(8, 16000), (5, 32000)])
def test_aac_trailers_use_the_sample_rate_of_the_stream(monkeypatch, rate_index, rate):
    # Protect reads the AAC trailer ticks as samples. On an 11025 Hz clock its
    # output stamped 64 ms frames of a 16 kHz track 44 ms apart.
    step_ms = 1024 * 1000 // rate
    tags = [flv_tag(8, 0, aac_config(rate_index))]
    tags += [flv_tag(8, i * step_ms, b"\xaf\x01" + bytes(20)) for i in range(200)]
    tags.append(flv_tag(9, 199 * step_ms, b"\x17\x01" + bytes(20)))
    arrivals = [1.0] + [1.0 + i * step_ms / 1000 for i in range(200)]
    arrivals.append(arrivals[-1])
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    stream = [t for t in read_stream(out) if t["type"] != 18]
    audio = [t for t in stream if t["type"] == 8]
    assert {t["rate"] for t in audio} == {rate}
    ticks = [round(t["seconds"] * rate) for t in audio[1:]]
    assert {b - a for a, b in zip(ticks, ticks[1:])} <= {1023, 1024, 1025}
    assert stream[-1]["rate"] == 90000


# --- 64-bit ticks, clocks and sample rates ----------------------------------

AAC_16K = b"\xaf\x00\x14\x08"
RAW_AAC = b"\xaf\x01" + bytes(20)


def av_tags(start_ms, count):
    """Video, three Opus packets and one AAC frame every 64 ms."""
    tags = [flv_tag(8, start_ms, AAC_16K)]
    for i in range(count):
        at = start_ms + i * 64
        tags.append(flv_tag(9, at, b"\x17\x01" + bytes(20)))
        tags += [flv_tag(10, at + j * 20, b"\xb8" + bytes(159)) for j in (0, 1, 2)]
        tags.append(flv_tag(8, at, RAW_AAC))
    return tags


def real_time(tags, at):
    """Arrival times that follow the video tags of av_tags()."""
    times, now = [], at
    for tag in tags:
        if tag[0] == 9:
            now += 0.064
        times.append(now)
    return times


def of(stream, kind):
    return [t for t in stream if t["type"] == kind]


def test_ticks_carry_on_past_32_bits(monkeypatch):
    # A real camera sends the whole 64-bit tick count. Cut to 32 bits, video
    # stepped back every 13.3 h and Protect dropped the stream each time.
    tags = av_tags(0, 120)
    tags.insert(1, flv_tag(18, 0, b"\x02\x00\x01x"))
    start = 1000.0
    late = 100_000.0  # past the wrap of all three clocks (90k, 48k, 16k)
    out = run_main(monkeypatch, tags, [start] + real_time(tags, start + late))

    stream = read_stream(out)
    for kind, rate in ((9, 90000), (10, 48000), (8, 16000), (18, 90000)):
        seconds = [t["seconds"] for t in of(stream, kind)]
        assert {t["rate"] for t in of(stream, kind)} == {rate}, kind
        assert min(seconds) > 2**32 / rate or kind == 8, kind
        assert seconds == sorted(seconds)
        assert seconds[0] == pytest.approx(late, abs=1.0)


def test_script_tags_use_the_video_clock(monkeypatch):
    tags = [flv_tag(18, 0, b"\x02\x00\x01x"), flv_tag(8, 0, AAC_16K)]
    tags += [flv_tag(8, i * 64, RAW_AAC) for i in range(100)]
    out = run_main(monkeypatch, tags, [START] + real_time(tags, START))

    scripts = of(read_stream(out), 18)
    assert len(scripts) == 3  # the source's own, onClockSync and onMpma
    assert {t["rate"] for t in scripts} == {90000}


def bits(*fields):
    """AudioSpecificConfig bytes from (value, width) fields."""
    value, width = 0, 0
    for field, size in fields:
        value, width = value << size | field, width + size
    pad = -width % 8
    return b"\xaf\x00" + (value << pad).to_bytes((width + pad) // 8, "big")


@pytest.mark.parametrize(
    "payload,rate",
    [
        (AAC_16K, 16000),
        (bits((2, 5), (5, 4), (1, 4)), 32000),
        (bits((2, 5), (15, 4), (22000, 24), (1, 4)), 22000),  # explicit rate
        (bits((31, 5), (10, 6), (8, 4), (1, 4)), 16000),  # escaped object type
        (bits((2, 5), (13, 4), (1, 4)), None),  # reserved index
        (b"\xaf\x00", None),  # ffmpeg's empty header when it copies ADTS
        (b"\x2f\x00\x14\x08", None),  # not AAC
        (RAW_AAC, None),
    ],
)
def test_aac_sample_rate_reads_every_form(payload, rate):
    assert clock_sync.aac_sample_rate(payload) == rate


def test_an_empty_aac_header_is_not_forwarded(monkeypatch):
    tags = [flv_tag(8, 0, b"\xaf\x00"), flv_tag(8, 0, AAC_16K), flv_tag(8, 0, RAW_AAC)]
    out = run_main(monkeypatch, tags, [START] * 4)

    stream = read_stream(out)
    assert [t["payload"] for t in stream] == [AAC_16K, RAW_AAC]
    assert {t["rate"] for t in stream} == {16000}


def test_audio_of_unknown_rate_is_reported_once(monkeypatch, capfd):
    out = run_main(monkeypatch, audio_tags(5), [START] * 6)

    assert {t["rate"] for t in read_stream(out)} == {16000}
    assert capfd.readouterr().err.count("sample rate unknown") == 1


@pytest.mark.parametrize("kind,head", [(9, b"\x17\x01"), (8, b"\xaf\x01")])
def test_a_source_step_back_does_not_reach_the_trailer(monkeypatch, kind, head):
    # Protect drops the connection on any step back within a track.
    stamps = [i * 66 for i in range(20)] + [18 * 66] + [i * 66 for i in range(20, 30)]
    tags = [flv_tag(kind, at, head + bytes(20)) for at in stamps]
    times = [START] + [START + 1 + i * 0.066 for i in range(len(tags))]
    out = run_main(monkeypatch, tags, times)

    seconds = [t["seconds"] for t in read_stream(out)]
    assert seconds == sorted(seconds)
    assert seconds[-1] - seconds[0] == pytest.approx(29 * 0.066, abs=0.01)


def test_a_host_clock_step_does_not_move_the_timeline(monkeypatch):
    tags = audio_tags(400)  # 12.8 s, two markers
    times = [START] + [START + i * AUDIO_STEP for i in range(400)]

    def stepped(now):
        return now - 3600 if now > START + 7 else now

    out = run_main(monkeypatch, tags, times, wall=stepped)

    stream = read_stream(out)
    seconds = [t["seconds"] for t in of(stream, 8)]
    steps = [b - a for a, b in zip(seconds, seconds[1:])]
    assert max(steps) < 0.034 and min(steps) > 0.030
    walls = [
        amf_number(m["payload"], "wallClock") / 1000
        - amf_number(m["payload"], "streamClock") / 1000
        for m, _ in markers_with_their_tag(stream)
    ]
    # The marker follows the corrected wall-clock.
    assert walls[0] - walls[-1] == pytest.approx(3600, abs=0.01)


@pytest.mark.parametrize("index,rate", [(4, 44100), (3, 48000), (7, 22050)])
def test_aac_ticks_are_one_frame_apart_at_any_rate(monkeypatch, index, rate):
    # FLV rounds timestamps to whole ms; a camera counts samples.
    frame_ms = [round(i * 1024 * 1000 / rate) for i in range(300)]
    tags = [flv_tag(8, 0, bits((2, 5), (index, 4), (1, 4)))]
    tags += [flv_tag(8, ms, RAW_AAC) for ms in frame_ms]
    times = [START, START + 1] + [START + 1 + i * 1024 / rate for i in range(300)]
    out = run_main(monkeypatch, tags, times)

    audio = [t for t in read_stream(out) if t["type"] == 8][1:]
    ticks = [round(t["seconds"] * rate) for t in audio]
    steps = {b - a for a, b in zip(ticks, ticks[1:])}
    assert steps <= set(range(1022, 1027))


def test_the_opus_setup_tag_outlasts_a_long_wait_for_aac(monkeypatch, capfd):
    setup = flv_tag(10, 0, clock_sync.OPUS_SETUP)
    tags = [setup]
    tags += [flv_tag(10, i * 20, b"\xb8" + bytes(159)) for i in range(700)]
    tags.append(flv_tag(8, 20_000, RAW_AAC))
    out = run_main(monkeypatch, tags, [START] + [START + 1.0] * len(tags))

    opus = [t for t in read_stream(out) if t["type"] == 10]
    assert opus[0]["payload"] == clock_sync.OPUS_SETUP
    assert len(opus) == 1 + clock_sync.AudioOrder.MAX_HELD
    assert capfd.readouterr().err.count("Opus dropped") == 1


def test_a_late_opus_packet_does_not_step_back(monkeypatch):
    late = flv_tag(10, 20, b"\xb8" + bytes(159))
    tags = [
        flv_tag(8, 0, AAC_16K),
        flv_tag(10, 0, b"\xb8" + bytes(159)),
        flv_tag(8, 64, RAW_AAC),
        late,  # belonged before the AAC frame just written
        flv_tag(8, 128, RAW_AAC),
    ]
    out = run_main(
        monkeypatch, tags, [START, START, START, START + 0.064] + [START + 0.128] * 2
    )

    audio = [t for t in read_stream(out) if t["type"] in (8, 10)]
    assert [t["timestamp"] for t in audio] == [0, 0, 64, 64, 128]
    seconds = [t["seconds"] for t in audio]
    assert seconds == sorted(seconds)
    # The late packet sits after the previous AAC stamp, not on top of it.
    assert seconds[3] > seconds[2]


@pytest.mark.parametrize("wrap", [2**31, 2**32])
def test_ffmpeg_wraps_at_31_bits_while_opus_counts_on(monkeypatch, wrap):
    # After 24.9 days ffmpeg's FLV timestamps restart at 0; the Opus ones that
    # unifi.opus_mux writes keep counting.
    start = wrap - 3200
    tags = [flv_tag(8, start % wrap, AAC_16K)]
    for i in range(100):
        at = start + i * 64
        tags.append(flv_tag(9, at % wrap, b"\x17\x01" + bytes(20)))
        tags += [
            flv_tag(10, (at + j * 20) % 2**32, b"\xb8" + bytes(159)) for j in (0, 1, 2)
        ]
        tags.append(flv_tag(8, at % wrap, RAW_AAC))
    out = run_main(monkeypatch, tags, [START] + real_time(tags, START))

    stream = [t for t in read_stream(out) if t["type"] in (8, 10)]
    assert len(stream) >= 101 + 300 - 6
    # Neither the trailer nor the FLV timestamp written ever goes back.
    seconds = [t["seconds"] for t in stream]
    assert seconds == sorted(seconds)
    # The written milliseconds carry on over the wrap (they are 32 bits).
    stamps = [(t["timestamp"] - stream[0]["timestamp"]) % 2**32 for t in stream]
    assert stamps == sorted(stamps)
    assert stamps[-1] < 10_000


def test_audio_trailing_video_does_not_speed_up_the_slew():
    # A camera clock 1 % slow, so the offset is always creeping. Audio 0.3 s
    # behind video must not count the same media time again and again.
    clock = TrailerClock()
    for i in range(1000):
        media = i * 0.064
        clock.stamp(media, 1.0 + media * 1.01)
        clock.stamp(media - 0.3, 1.0 + media * 1.01)

    creep = clock.project(1000.0) - 1001.0  # far ahead of the freshness floor
    assert creep <= TrailerClock.MAX_SLEW * 64 + 0.001


def test_a_script_tag_does_not_steer_the_clock(monkeypatch):
    tags = [flv_tag(9, i * 66, b"\x17\x01" + bytes(20)) for i in range(80)]
    tags.insert(60, flv_tag(18, 0, b"\x02\x00\x01x"))  # stamped 0 mid-stream
    # The frames after it are delivered 0.6 s late.
    times = [START + 1 + i * 0.066 + (0.6 if i > 60 else 0) for i in range(81)]
    out = run_main(monkeypatch, tags, [START] + times)

    video = [t for t in read_stream(out) if t["type"] == 9]
    steps = [b["seconds"] - a["seconds"] for a, b in zip(video, video[1:])]
    assert all(abs(step - 0.066) < 0.002 for step in steps)


def test_every_track_stays_fresh_through_a_stall(monkeypatch):
    # 5 s held up and then delivered at once: video, AAC and Opus must all
    # stay within what Protect accepts, and keep going forward.
    tags = av_tags(0, 150)
    held_from = START + 2.0
    arrivals = [
        held_from + 5.0 if held_from < at < held_from + 5.0 else at
        for at in real_time(tags, START)
    ]
    out = run_main(monkeypatch, tags, [START] + arrivals)

    stream = read_stream(out)
    for kind in (9, 8, 10):
        sent = [at - START for tag, at in zip(tags, arrivals) if tag[0] == kind]
        got = [t["seconds"] for t in of(stream, kind)]
        assert len(got) >= len(sent) - 6, kind
        assert max(a - g for a, g in zip(sent, got)) <= 0.81, kind
        assert got == sorted(got), kind


# --- a video track that stops moving ---------------------------------------


def audio_and_video(video_ms, count=700):
    """AAC every 64 ms, and a video frame each time stamped `video_ms(i)`."""
    tags = [flv_tag(8, 0, AAC_16K)]
    times = [START, START]
    for i in range(count):
        tags.append(flv_tag(8, i * 64, RAW_AAC))
        times.append(START + 1 + i * 0.064)
        at = video_ms(i)
        if at is not None:
            tags.append(flv_tag(9, at, b"\x17\x01" + bytes(20)))
            times.append(START + 1 + i * 0.064)
    return tags, times


@pytest.mark.parametrize(
    "video_ms",
    [
        lambda i: min(i, 50) * 64,  # ffmpeg holds the last timestamp
        lambda i: i * 64 if i < 50 else None,  # no video at all
    ],
)
def test_video_left_far_behind_audio_ends_the_pipeline(monkeypatch, capfd, video_ms):
    # Protect cannot tell: the trailer times are clamped. Ending here lets the
    # stream watchdog start a fresh pipeline.
    tags, times = audio_and_video(video_ms)

    with pytest.raises(SystemExit):
        run_main(monkeypatch, tags, times)

    assert capfd.readouterr().err.count("video stopped advancing") == 1


@pytest.mark.parametrize(
    "video_ms",
    [
        lambda i: i * 64,
        lambda i: (i + (1000 if i >= 300 else 0)) * 64,  # a jump forward
        lambda i: i * 64 + 40_000 if i >= 300 else i * 64,  # video ahead
    ],
)
def test_video_that_keeps_up_does_not_end_the_pipeline(monkeypatch, video_ms):
    tags, times = audio_and_video(video_ms)

    run_main(monkeypatch, tags, times)


def test_audio_that_stops_does_not_end_the_pipeline(monkeypatch):
    # A dead microphone must not restart the video over and over.
    tags, times = audio_and_video(lambda i: i * 64)
    silent = [
        (tag, at)
        for tag, at in zip(tags, times[1:])
        if not (tag[0] == 8 and tag[11:13] == b"\xaf\x01" and at > START + 5)
    ]

    run_main(monkeypatch, [t for t, _ in silent], [START] + [a for _, a in silent])


# --- video frames stay far enough apart to be told apart -------------------

# The recorder can drop a video frame stamped in the same millisecond as the one
# before it.
MIN_STEP = 0.0019  # 2 ms, less the truncation to whole 90 kHz ticks


def video_stamps(monkeypatch, media_ms, arrivals):
    tags = [flv_tag(9, ms, b"\x17\x01" + bytes(20)) for ms in media_ms]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])
    return [t["seconds"] for t in read_stream(out) if t["type"] == 9]


def steps(stamps):
    return [b - a for a, b in zip(stamps, stamps[1:])]


def paced(count, step=0.066):
    return [1.0 + i * step for i in range(count)]


def test_video_frames_that_arrive_together_stay_apart(monkeypatch):
    # Ten frames handed over at once, ahead of their usual time.
    arrivals = paced(60)
    arrivals[20:30] = [arrivals[20]] * 10
    got = video_stamps(monkeypatch, [i * 66 for i in range(60)], arrivals)
    assert min(steps(got)) >= MIN_STEP


def test_video_frames_with_one_source_time_stay_apart(monkeypatch):
    media = [i * 66 for i in range(30)]
    media[11] = media[10]
    media[12] = media[10] + 1
    got = video_stamps(monkeypatch, media, paced(30))
    assert min(steps(got)) >= MIN_STEP


def test_video_frames_held_by_a_stall_stay_apart(monkeypatch):
    arrivals = paced(200)
    held = [i for i, a in enumerate(arrivals) if 3.0 < a < 8.0]
    for i in held:
        arrivals[i] = arrivals[held[-1]]
    got = video_stamps(monkeypatch, [i * 66 for i in range(200)], arrivals)
    assert min(steps(got)) >= MIN_STEP
    # Still within what Protect accepts.
    assert max(a - g for a, g in zip(arrivals, got)) <= 0.81


def test_video_timing_returns_to_the_source_after_a_burst(monkeypatch):
    arrivals = paced(90)
    arrivals[20:30] = [arrivals[20]] * 10
    got = video_stamps(monkeypatch, [i * 66 for i in range(90)], arrivals)
    assert all(abs(step - 0.066) < 0.001 for step in steps(got)[-30:])
    assert got[-1] <= arrivals[-1] + 1e-3


def test_a_ten_second_backlog_is_not_stamped_ahead_of_its_arrival(monkeypatch):
    # ffmpeg holds video at most 10 s: 300 frames of 30 fps, delivered at once.
    arrivals = paced(360, 0.033)
    arrivals[30:330] = [arrivals[329]] * 300
    got = video_stamps(monkeypatch, [i * 33 for i in range(360)], arrivals)
    assert min(steps(got)) >= MIN_STEP
    assert max(g - a for g, a in zip(got, arrivals)) <= 1e-3


def test_a_media_time_restart_keeps_video_moving_forward(monkeypatch):
    media = [100_000 + i * 66 for i in range(40)] + [i * 66 for i in range(40)]
    arrivals = paced(80)
    arrivals[40:50] = [arrivals[40]] * 10
    got = video_stamps(monkeypatch, media, arrivals)
    assert min(steps(got)) >= MIN_STEP


def test_the_marker_of_a_pushed_video_frame_matches_its_trailer(monkeypatch):
    tags = [flv_tag(9, i * 66, b"\x17\x01" + bytes(20)) for i in range(300)]
    # Twenty frames handed over at once, over the frame at 5016 ms, which gets
    # the first marker: that frame is one the spacing rule moves.
    arrivals = paced(300)
    arrivals[70:90] = [arrivals[70]] * 20
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])
    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) >= 3
    assert 5016 in [tag["timestamp"] for _, tag in pairs]
    for marker, tag in pairs:
        data = marker["payload"]
        value = {}
        for name in (b"streamClock", b"wallClock"):
            at = data.index(name) + len(name) + 1
            value[name] = struct.unpack(">d", data[at : at + 8])[0]
        assert marker["seconds"] == pytest.approx(tag["seconds"], abs=2 / 90000)
        assert value[b"streamClock"] == pytest.approx(tag["seconds"] * 1000, abs=1)
        assert value[b"wallClock"] / 1000 - START == pytest.approx(
            tag["seconds"], abs=0.001
        )


def test_a_sequence_header_and_its_first_keyframe_both_go_out(monkeypatch):
    tags = [
        flv_tag(9, 0, b"\x17\x00" + bytes(20)),
        flv_tag(9, 0, b"\x17\x01" + bytes(20)),
        flv_tag(9, 66, b"\x27\x01" + bytes(20)),
    ]
    out = run_main(monkeypatch, tags, [START, START + 1, START + 1, START + 1.066])
    got = [t["seconds"] for t in read_stream(out) if t["type"] == 9]
    assert got == pytest.approx([1.0, 1.002, 1.066], abs=1e-4)


def test_spacing_moves_video_only_a_little_against_audio(monkeypatch):
    # 5 s held up and then delivered at once, with both audio tracks.
    tags = av_tags(0, 150)
    held_from = START + 2.0
    arrivals = [
        held_from + 5.0 if held_from < at < held_from + 5.0 else at
        for at in real_time(tags, START)
    ]
    out = run_main(monkeypatch, tags, [START] + arrivals)
    stream = read_stream(out)
    video = [(t["timestamp"], t["seconds"]) for t in of(stream, 9)]
    audio = {t["timestamp"]: t["seconds"] for t in of(stream, 8)}
    apart = [abs(s - audio[ms]) for ms, s in video if ms in audio]
    # 2 ms for each of the 78 frames that were held, and one frame of slack.
    assert max(apart) <= 78 * 0.002 + 0.07
