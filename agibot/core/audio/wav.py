import io
import math
import struct
import wave
from array import array


# 本工作流统一的音频规格：入库时一次性规范化，运行时不做任何重采样
# （纯 Python 重采样质量差，而 audioop.ratecv 在 3.13 已被移除）
SAMPLE_RATE = 24000
BIT_DEPTH = 16
CHANNELS = 1

INT16_MIN = -32768
INT16_MAX = 32767


def float_to_int16(value):
    """浮点样本 → int16，四舍五入后钳位。取整规则沿用上游数据契约 §1.3（上游源仓库文档，未随导出带入）。"""
    rounded = int(value + math.copysign(0.5, value))
    return max(INT16_MIN, min(INT16_MAX, rounded))


def silence(num_samples):
    """全零 int16 样本序列。"""
    return array("h", bytes(max(int(num_samples), 0) * 2))


def seconds_to_samples(seconds, sample_rate=SAMPLE_RATE):
    return max(round(float(seconds) * sample_rate), 0)


def samples_to_seconds(num_samples, sample_rate=SAMPLE_RATE):
    return num_samples / sample_rate


def samples_to_wav(samples, sample_rate=SAMPLE_RATE):
    """int16 样本序列 → WAV 字节流（单声道 16 bit）。"""
    if not isinstance(samples, array) or samples.typecode != "h":
        samples = array("h", samples)
    return pcm_to_wav(samples.tobytes(), sample_rate, CHANNELS, BIT_DEPTH)


def wav_to_samples(data):
    """WAV 字节流 → (array('h'), sample_rate)。只接受单声道 16 bit，不做隐式转换。"""
    with wave.open(io.BytesIO(data), "rb") as wav:
        if wav.getnchannels() != CHANNELS:
            raise ValueError(f"只支持单声道，实际 {wav.getnchannels()} 声道")
        if wav.getsampwidth() * 8 != BIT_DEPTH:
            raise ValueError(f"只支持 16 bit，实际 {wav.getsampwidth() * 8} bit")
        frames = wav.readframes(wav.getnframes())
        return array("h", frames), wav.getframerate()


def pcm_to_wav(pcm_data, sample_rate, channels, bit_depth):
    """将裸 PCM 数据包装为标准 WAV 文件字节流（模型返回的音频数据不带 WAV 头）。"""
    byte_rate = sample_rate * channels * bit_depth // 8
    block_align = channels * bit_depth // 8
    data_size = len(pcm_data)

    header = b"RIFF"
    header += struct.pack("<I", 36 + data_size)
    header += b"WAVE"
    header += b"fmt "
    header += struct.pack("<I", 16)
    header += struct.pack("<H", 1)
    header += struct.pack("<H", channels)
    header += struct.pack("<I", sample_rate)
    header += struct.pack("<I", byte_rate)
    header += struct.pack("<H", block_align)
    header += struct.pack("<H", bit_depth)
    header += b"data"
    header += struct.pack("<I", data_size)

    return header + pcm_data


class WavSliceReader:
    """按需打开一次源 WAV 文件，重复按起止时间（秒）切片读取，返回完整 WAV 字节流。"""

    def __init__(self, path):
        self._wav = wave.open(str(path), "rb")
        self.sample_rate = self._wav.getframerate()
        self.channels = self._wav.getnchannels()
        self.bit_depth = self._wav.getsampwidth() * 8
        self.frames = self._wav.getnframes()
        # 总时长直接给出来：调用方要判「这个文件够不够长、要不要只取前 N 秒」时，否则得自己
        # 再 `wave.open` 一遍同一个文件（素材级校验就是这么用的）
        self.duration = samples_to_seconds(self.frames, self.sample_rate)

    def read_slice(self, start, end):
        start_frame = round(float(start) * self.sample_rate)
        end_frame = round(float(end) * self.sample_rate)
        self._wav.setpos(max(start_frame, 0))
        pcm_data = self._wav.readframes(max(end_frame - start_frame, 0))
        return pcm_to_wav(pcm_data, self.sample_rate, self.channels, self.bit_depth)

    def close(self):
        self._wav.close()
