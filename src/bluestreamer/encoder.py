"""In-process MP3 streaming encoder powered by PyAV (bundled libavcodec/libmp3lame)."""

from __future__ import annotations

from collections.abc import Callable

import av
from av.audio.resampler import AudioResampler


def parse_bitrate(value: str | int) -> int:
    """Parse a bitrate like '192k', '192000', or 192000 into bits per second."""
    if isinstance(value, int):
        if value <= 0:
            raise ValueError(f"Bitrate must be positive, got {value}")
        return value
    text = value.strip().lower()
    multiplier = 1
    if text.endswith("k"):
        multiplier = 1000
        text = text[:-1]
    elif text.endswith("m"):
        multiplier = 1_000_000
        text = text[:-1]
    bps = int(float(text) * multiplier)
    if bps <= 0:
        raise ValueError(f"Bitrate must be positive, got {value!r}")
    return bps


class _CallbackSink:
    """Minimal writable sink that forwards muxed MP3 bytes to a callback."""

    def __init__(self, on_chunk: Callable[[bytes], None]) -> None:
        self._on_chunk = on_chunk

    def write(self, data: bytes | bytearray | memoryview) -> int:
        raw = bytes(data)
        if raw:
            self._on_chunk(raw)
        return len(raw)

    def flush(self) -> None:
        pass


class Mp3Encoder:
    """Encodes arbitrary chunks of raw interleaved s16le PCM into live MP3 frames."""

    def __init__(
        self,
        *,
        on_chunk: Callable[[bytes], None],
        rate: int = 44100,
        channels: int = 2,
        bitrate: str | int = "192k",
    ) -> None:
        self._rate = rate
        self._channels = channels
        self._layout = "stereo" if channels == 2 else "mono" if channels == 1 else f"{channels}c"
        self._frame_bytes = channels * 2  # s16le = 2 bytes per sample per channel
        self._remainder = bytearray()
        self._closed = False

        bps = parse_bitrate(bitrate)
        self._container = av.open(
            _CallbackSink(on_chunk),
            mode="w",
            format="mp3",
            options={"id3v2_version": "0", "write_xing": "0"},
        )
        self._stream = self._container.add_stream("libmp3lame", rate=rate, layout=self._layout)
        # PyAV 19 prefers cctx.bit_rate over deprecated AudioStream.bit_rate
        self._stream.cctx.bit_rate = bps
        self._resampler = AudioResampler(
            format=self._stream.cctx.format,
            layout=self._layout,
            rate=rate,
        )

    def feed(self, pcm_bytes: bytes) -> None:
        """Feed raw s16le PCM bytes and immediately emit any completed MP3 packets."""
        if self._closed or not pcm_bytes:
            return
        self._remainder.extend(pcm_bytes)
        usable = (len(self._remainder) // self._frame_bytes) * self._frame_bytes
        if usable == 0:
            return
        samples = usable // self._frame_bytes
        payload = bytes(self._remainder[:usable])
        del self._remainder[:usable]

        frame = av.AudioFrame(format="s16", layout=self._layout, samples=samples)
        frame.sample_rate = self._rate
        frame.planes[0].update(payload)

        for resampled in self._resampler.resample(frame):
            for pkt in self._stream.encode(resampled):
                self._container.mux(pkt)

    def close(self) -> None:
        """Flush buffered samples and close the MP3 muxer."""
        if self._closed:
            return
        self._closed = True
        try:
            for resampled in self._resampler.resample(None):
                for pkt in self._stream.encode(resampled):
                    self._container.mux(pkt)
            for pkt in self._stream.encode(None):
                self._container.mux(pkt)
        finally:
            self._container.close()
