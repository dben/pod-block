import shutil
import subprocess

import numpy as np
import pytest

from podblock.fingerprint import FingerprintConfig, decode_audio, fingerprint_samples, frames_to_seconds
from podblock.matcher import MatchParams, common_runs, self_runs
from podblock.pipeline import Paths, _cut_points, find_common_blocks
from podblock.store import Store

CONFIG = FingerprintConfig()
SAMPLE_RATE = CONFIG.sample_rate
ALL_CONFIGS = [FingerprintConfig(high_band=h, split_bands=s) for h in (False, True) for s in (False, True)]


def fingerprint(samples, config=CONFIG):
    if config.sample_rate != SAMPLE_RATE:
        samples = samples[:: SAMPLE_RATE // config.sample_rate]  # fine for test signals under 4 kHz
    return fingerprint_samples(samples, config)


def fake_audio(seconds: float, seed: int) -> np.ndarray:
    """Noise plus a random melody, which gives the peak picker plenty to grab."""
    rng = np.random.default_rng(seed)
    n = int(seconds * SAMPLE_RATE)
    out = rng.normal(0, 0.02, n)
    note = int(0.12 * SAMPLE_RATE)
    t = np.arange(note) / SAMPLE_RATE
    for start in range(0, n - note, note):
        for freq in rng.uniform(150, 3500, size=3):
            out[start:start + note] += 0.1 * np.sin(2 * np.pi * freq * t) * np.hanning(note)
    return out.astype(np.float32)


@pytest.fixture(scope="module")
def jingle():
    return fake_audio(40, seed=99)


def episode(parts):
    return np.concatenate(parts)


@pytest.mark.parametrize("config", ALL_CONFIGS, ids=lambda c: c.name)
def test_finds_shared_block_at_different_positions(jingle, config):
    a = episode([fake_audio(60, 1), jingle, fake_audio(50, 2)])
    b = episode([fake_audio(15, 3), jingle, fake_audio(90, 4)])
    fa, fb = fingerprint(a, config), fingerprint(b, config)

    runs = common_runs(fa.hashes, fa.times, fb.hashes, fb.times, MatchParams())

    assert len(runs) == 1
    run = runs[0]
    assert frames_to_seconds(run.a_start) == pytest.approx(60, abs=2)
    assert frames_to_seconds(run.a_end) == pytest.approx(100, abs=2)
    assert frames_to_seconds(run.b_start) == pytest.approx(15, abs=2)


def test_unrelated_audio_has_no_shared_blocks():
    fa, fb = fingerprint(fake_audio(120, 5)), fingerprint(fake_audio(120, 6))
    assert common_runs(fa.hashes, fa.times, fb.hashes, fb.times, MatchParams()) == []


def test_store_recognises_block_in_new_audio(tmp_path, jingle):
    a = episode([fake_audio(30, 7), jingle, fake_audio(30, 8)])
    fa = fingerprint(a)
    store = Store(tmp_path / "db.sqlite")
    seg_id = store.add_segment(fa.slice(30, 70), None, 30, 70)

    # A new episode that carries only the first half of the block, with noise added.
    rng = np.random.default_rng(0)
    half = jingle[: 20 * SAMPLE_RATE] + rng.normal(0, 0.03, 20 * SAMPLE_RATE).astype(np.float32)
    c = episode([fake_audio(100, 9), half, fake_audio(20, 10)])
    matches = store.scan(fingerprint(c), MatchParams())

    assert [m.segment_id for m in matches] == [seg_id]
    assert matches[0].start == pytest.approx(100, abs=2)
    assert matches[0].end == pytest.approx(120, abs=2)
    assert matches[0].segment_start == pytest.approx(0, abs=2)


def test_uncovered_returns_only_new_audio(tmp_path, jingle):
    fa = fingerprint(episode([jingle, fake_audio(30, 11)]))
    store = Store(tmp_path / "db.sqlite")
    store.add_segment(fa.slice(0, 40), None, 0, 40)

    gaps = [g for g in store.uncovered(fa, MatchParams()) if g[1] - g[0] > 1]

    assert len(gaps) == 1
    assert gaps[0][0] == pytest.approx(40, abs=2)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_survives_mp3_encoding(tmp_path, jingle):
    def to_mp3(samples, name, bitrate):
        wav = tmp_path / f"{name}.raw"
        wav.write_bytes((samples * 32767).astype(np.int16).tobytes())
        mp3 = tmp_path / f"{name}.mp3"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
                        "-i", str(wav), "-ar", "44100", "-b:a", bitrate, str(mp3)], check=True)
        return decode_audio(mp3, SAMPLE_RATE)

    a = to_mp3(episode([fake_audio(20, 12), jingle, fake_audio(20, 13)]), "a", "128k")
    b = to_mp3(episode([fake_audio(45, 14), jingle, fake_audio(10, 15)]), "b", "48k")
    fa, fb = fingerprint(a), fingerprint(b)

    runs = common_runs(fa.hashes, fa.times, fb.hashes, fb.times, MatchParams())

    assert len(runs) == 1
    assert runs[0].length_sec == pytest.approx(40, abs=3)


def test_scan_finds_every_repeat_of_a_block(tmp_path, jingle):
    fa = fingerprint(episode([jingle, fake_audio(10, 16)]))
    store = Store(tmp_path / "db.sqlite")
    seg_id = store.add_segment(fa.slice(0, 40), None, 0, 40)

    c = episode([fake_audio(30, 17), jingle, fake_audio(60, 18), jingle])
    matches = store.scan(fingerprint(c), MatchParams())

    assert [m.segment_id for m in matches] == [seg_id, seg_id]
    assert [round(m.start) for m in matches] == pytest.approx([30, 130], abs=2)


def test_finds_audio_played_twice_in_one_episode(jingle):
    fa = fingerprint(episode([fake_audio(30, 11), jingle, fake_audio(80, 12), jingle, fake_audio(20, 13)]))

    runs = self_runs(fa.hashes, fa.times, MatchParams())

    assert len(runs) == 1
    assert frames_to_seconds(runs[0].a_start) == pytest.approx(30, abs=2)
    assert frames_to_seconds(runs[0].a_end) == pytest.approx(70, abs=2)
    assert frames_to_seconds(runs[0].b_start) == pytest.approx(150, abs=2)


def test_one_episode_with_nothing_repeated_matches_nothing_in_itself():
    fa = fingerprint(fake_audio(180, 14))
    assert self_runs(fa.hashes, fa.times, MatchParams()) == []


def test_looped_music_bed_is_not_a_repeat():
    loop = fake_audio(12, 15)
    fa = fingerprint(episode([fake_audio(30, 16), *[loop] * 8, fake_audio(30, 17)]))
    assert self_runs(fa.hashes, fa.times, MatchParams()) == []


def test_single_episode_gets_a_block_for_an_ad_it_plays_twice(tmp_path, jingle):
    store = Store(tmp_path / "db.sqlite")
    fp = fingerprint(episode([fake_audio(30, 18), jingle, fake_audio(80, 19), jingle, fake_audio(20, 20)]))
    fp_path = Paths(tmp_path).fingerprint("ep", CONFIG)
    fp.save(fp_path)
    ep_id = store.upsert_episode("ep", fingerprint_path=str(fp_path), duration=fp.duration)

    assert find_common_blocks(store, [ep_id], MatchParams()) == 1
    found = sorted((round(m.start), round(m.end)) for m in store.occurrences_for_episode(ep_id))
    assert found == [(pytest.approx(30, abs=2), pytest.approx(70, abs=2)),
                     (pytest.approx(150, abs=2), pytest.approx(190, abs=2))]
    assert store.was_compared(ep_id, ep_id)
    assert find_common_blocks(store, [ep_id], MatchParams()) == 0  # not compared again


def test_cut_points_keep_pieces_long_enough():
    # Edges at 0/40/41 and 75 split a 100 s block into 0-40.5, 40.5-75, 75-100;
    # the edge at 95 would leave a 5 s piece, so it is ignored.
    edges = [0, 40, 41, 75, 95, 100]
    assert _cut_points(edges, 100, 10) == pytest.approx([40.5, 75])


def bare_block(store, block_type="repeated", manual=0, podcast=None):
    cur = store.db.execute("INSERT INTO segments (podcast_id, source_start, source_end, hashes, times, type, "
                           "type_manual) VALUES (?, 0, 1, x'', x'', ?, ?)", (podcast, block_type, manual))
    store.db.commit()
    return cur.lastrowid


def test_a_podcasts_own_types_apply_to_its_episodes_only(tmp_path):
    store = Store(tmp_path / "s.sqlite")
    a, b = store.podcast_id("A"), store.podcast_id("B")
    block = bare_block(store)
    store.set_podcast_type(a, block, "kept")
    assert store.types(a)[block] == "kept"
    assert store.types(b)[block] == "repeated" and store.types()[block] == "repeated"
    with pytest.raises(ValueError):
        store.set_podcast_type(a, block, "bumper")
    piece = bare_block(store)
    store.carry_types(block, piece)  # a block split in pieces keeps its podcasts' types
    assert store.podcast_types(a) == {block: "kept", piece: "kept"}
    store.set_podcast_type(a, block, None)
    store.delete_segment(piece)
    assert store.podcast_types(a) == {}


def test_old_hand_types_for_every_podcast_go_back_to_automatic(tmp_path):
    store = Store(tmp_path / "s.sqlite")
    blocks = [bare_block(store, t, 1) for t in ("intro", "outro", "show", "ignored")]
    store.db.execute("ALTER TABLE segments DROP COLUMN by_hand")  # as a store made before podcasts had own types
    store.db.commit()
    store.close()
    store = Store(tmp_path / "s.sqlite")
    assert [store.segment(b)["type"] for b in blocks] == ["repeated", "repeated", "repeated", "ignored"]
    assert store.hand_typed() == {blocks[-1]}
    assert store.segment(blocks[0])["by_hand"] == 0


def test_landmark_slices_keep_anchor_order_and_fan_out():
    from podblock.fingerprint import landmark_hashes

    # Same frame, six valid successors, then one beyond the time window.
    t = np.array([0, 0, 1, 2, 3, 4, 5, 6, 80])
    f = np.full(len(t), 12)
    hashes, anchors = landmark_hashes(t, f, band=1)
    expected = [(start, end - start) for k in range(1, len(t))
                for start, end in zip(t[:-k], t[k:], strict=True) if 1 <= end - start <= 5]
    assert anchors.tolist() == [start for start, _ in expected]
    assert hashes.tolist() == [(1 << 23) | (12 << 14) | (128 << 6) | dt for _, dt in expected]
