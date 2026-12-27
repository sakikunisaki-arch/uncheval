"""Writes down what is said in one file, with Whisper large-v3. A program of its own, started by hearing.py.

The memory of the graphics card is only given back for certain when a process ends, and a
missing library of the card can end the process instead of raising an error. So this runs apart
from the app, and takes nothing from it: the question is one line of JSON on stdin, and the
answers are lines of JSON on stdout. It watches the app, and does not outlive it.
"""

import json
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

RATE = 16000
#: Megabytes on the graphics card. 5,500 were measured, and the rest is for what other programs do meanwhile.
CARD_NEEDS = 6500
THREADS = 8
#: Quieter than this (-60 dBFS) from beginning to end: nothing was recorded on these channels.
NOTHING = 0.001


class Trouble(Exception):
    """A reason for the screen."""


def say(**words):
    sys.stdout.write(json.dumps(words) + "\n")
    sys.stdout.flush()


def channel_groups(counts):
    """Which channels are listened to together, as [(stream, channels)], given the channels of each stream.

    Two at a time: left and right, or two microphones. Surround sound has the voices in the third channel.
    """
    groups, pair = [], []
    for stream, count in enumerate(counts):
        if count in (6, 8) and len(counts) == 1:
            return [[(stream, [0, 1, 2])], [(stream, list(range(3, count)))]]
        for channel in range(count):
            if pair and pair[-1][0] == stream:
                pair[-1][1].append(channel)
            else:
                pair.append((stream, [channel]))
            if sum(len(channels) for _, channels in pair) == 2:
                groups.append(pair)
                pair = []
    return groups + ([pair] if pair else [])


def begins(stream):
    return float(stream.start_time * stream.time_base) if stream.start_time is not None and stream.time_base else 0.0


def lasts(box):
    """Seconds of the picture, or of everything."""
    for stream in box.streams.video:
        if stream.duration and stream.time_base:
            return float(stream.duration * stream.time_base)
    return box.duration / 1_000_000 if box.duration else 0.0


def decode(path, group):
    """One channel at 16 kHz, mixed from the group. The first sample belongs to the first picture."""
    import av
    import numpy as np

    with av.open(path, metadata_errors="ignore") as box:
        streams = {box.streams.audio[n].index: (channels, av.AudioResampler(format="fltp", rate=RATE)) for n, channels in group}
        zero = begins(box.streams.video[0]) if box.streams.video else min(begins(s) for s in box.streams.audio)
        total, told = lasts(box), time.monotonic()
        parts = {index: [] for index in streams}

        def take(index, frames):
            for frame in frames:
                samples = frame.to_ndarray()[streams[index][0]].sum(axis=0)
                parts[index].append(samples.astype(np.float32))

        for packet in box.demux([box.streams.audio[n] for n, _ in group]):
            index = packet.stream.index
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                continue  # a damaged spot
            for frame in frames:
                at = float(frame.pts * frame.time_base) - zero if frame.pts is not None else 0.0
                if not parts[index]:
                    parts[index].append(round(at * RATE))  # samples to put in front, or to leave out
                take(index, streams[index][1].resample(frame))
                if total and time.monotonic() - told > 0.5:
                    told = time.monotonic()
                    say(reading=min(1.0, max(0.0, at / total)))
        for index, (_, resampler) in streams.items():
            if parts[index]:
                take(index, resampler.resample(None))

    voices = []
    for shift, *pieces in filter(None, parts.values()):
        samples = np.concatenate(pieces) if pieces else np.zeros(0, np.float32)
        voices.append(np.concatenate([np.zeros(shift, np.float32), samples]) if shift > 0 else samples[-shift:])
    out = np.zeros(max((len(v) for v in voices), default=0), np.float32)
    for voice in voices:
        out[: len(voice)] += voice
    return out / sum(len(channels) for _, channels in group)


def sound_of(path):
    """What is to be listened to (None: there is no sound), and how many seconds the file lasts."""
    import av

    try:
        with av.open(path, metadata_errors="ignore") as box:
            groups, seconds = channel_groups([s.codec_context.channels for s in box.streams.audio]), lasts(box)
    except (av.error.FFmpegError, OSError) as exc:
        raise Trouble("素材のファイルを開けません。この形式は、書き起こしに対応していない可能性があります。") from exc
    for group in groups:
        samples = decode(path, group)
        if len(samples) and max(samples.max(), -samples.min()) > NOTHING:
            return samples, seconds
    return None, seconds


def find_card_libraries():
    """The libraries of the graphics card that were installed as Python packages are found through PATH."""
    import site

    for folder in site.getsitepackages():
        for bin_folder in Path(folder, "nvidia").glob("*/bin"):
            os.add_dll_directory(str(bin_folder))
            os.environ["PATH"] = f"{bin_folder}{os.pathsep}{os.environ.get('PATH', '')}"


def free_on_card():
    """Megabytes free on the first NVIDIA card. 0: there is none."""
    os.environ["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"  # count the cards as nvidia-smi does
    try:
        answer = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],  # noqa: S607
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True,
        )  # fmt: skip
        return int(answer.stdout.split()[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def write_down(samples, model, device, speech):
    """The settings of the comparison of 2026-12-27, but each passage stands alone.

    With the words before it as a hint, the same programme came out differently each time (16.9 to 19.1
    percent of the characters wrong). Without, it came out the same (18.2 percent), in two thirds of the time.
    """
    from faster_whisper import WhisperModel

    whisper = WhisperModel(model, device=device, compute_type="float16" if device == "cuda" else "int8", cpu_threads=THREADS)
    # Unknown: the first half minute with speech decides, or up to four of them while Whisper is not sure.
    language = None if speech == "auto" else speech
    segments, info = whisper.transcribe(samples, language=language, language_detection_segments=4, word_timestamps=True, vad_filter=True, condition_on_previous_text=False)
    out = []
    for s in segments:
        out.append([float(s.start), float(s.end), s.text, [[float(w.start), float(w.end), w.word] for w in s.words or []]])
        say(at=float(s.end), of=len(samples) / RATE)
    return {"speech": info.language, "segments": out}


def work(ask):
    samples, seconds = sound_of(ask["path"])
    if samples is None:
        return say(seconds=seconds, segments=[])
    if ask["device"] != "cpu" and sys.platform != "darwin" and free_on_card() >= CARD_NEEDS:
        say(device="GPU")
        try:
            if sys.platform == "win32":
                find_card_libraries()
            return say(seconds=seconds, **write_down(samples, ask["model"], "cuda", ask["speech"]))
        except Exception as exc:
            print(f"the graphics card cannot be used: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
    say(device="CPU")
    say(seconds=seconds, **write_down(samples, ask["model"], "cpu", ask["speech"]))


def wait_for_the_end_of(pid):
    """Not by waiting on stdin: on Windows the libraries cannot be loaded while a thread does that."""
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if handle:
            kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0xFFFFFFFF)
        return
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(2)


def _end_with_the_app(pid):
    wait_for_the_end_of(pid)
    os._exit(1)


def main():
    ask = json.loads(sys.stdin.buffer.readline())
    threading.Thread(target=_end_with_the_app, args=(ask["app"],), daemon=True).start()
    code = 0
    try:
        work(ask)
    except Trouble as exc:
        say(error=str(exc))
    except MemoryError:
        say(error="メモリーが足りません。ほかのアプリを閉じて、もう一度試してください。")
    except Exception:
        traceback.print_exc()
        code = 1
    sys.stderr.flush()
    os._exit(code)  # the libraries of the card can stumble over an orderly end


if __name__ == "__main__":
    main()
