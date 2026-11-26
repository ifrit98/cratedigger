"""Write a minimal, valid DSF file of DSD silence.

ffmpeg can decode DSD but has no encoder for it, so a test that needs a
.dsf file has to make one by hand. The format is small enough to do that:
three little-endian chunks ("DSD ", "fmt ", "data"), with the audio stored
as 4096-byte blocks per channel, interleaved channel by channel.

    from fixtures.dsf_writer import write_dsf
    write_dsf("silence.dsf", rate=2822400, seconds=0.1)   # DSD64
    write_dsf("dsd512.dsf", rate=22579200, seconds=0.05)  # DSD512

Standard library only. The payload is DSD idle tone (0x69 = 01101001), the
bit pattern DSD uses for silence, so a player decodes it to near-zero.
"""
import struct

BLOCK = 4096          # bytes per channel per block, fixed by the format
SILENCE = 0x69        # DSD idle pattern

DSD64 = 2822400
DSD128 = 5644800
DSD256 = 11289600
DSD512 = 22579200


def write_dsf(path, rate=DSD64, seconds=0.1, channels=2):
    """Write `seconds` of DSD silence at `rate` Hz. Returns bytes written.

    The length is rounded up to whole 4096-byte blocks, as the format
    requires, so the file may be a few milliseconds longer than asked.
    """
    if channels not in (1, 2):
        raise ValueError("only mono and stereo are written here")
    bytes_per_channel = int(rate * seconds) // 8
    blocks = max(1, -(-bytes_per_channel // BLOCK))        # ceiling
    samples_per_channel = blocks * BLOCK * 8                # 1 bit each
    data = bytes([SILENCE]) * (blocks * BLOCK * channels)

    fmt_size = 52
    data_size = 12 + len(data)
    total = 28 + fmt_size + data_size

    out = bytearray()
    # "DSD " chunk: id, chunk size, total file size, metadata offset (none)
    out += b"DSD " + struct.pack("<QQQ", 28, total, 0)
    # "fmt " chunk
    out += b"fmt " + struct.pack(
        "<QIIIIIIQII",
        fmt_size,
        1,                      # format version
        0,                      # format id: DSD raw
        2 if channels == 2 else 1,   # channel type: stereo / mono
        channels,
        rate,
        1,                      # bits per sample (LSB first)
        samples_per_channel,
        BLOCK,
        0)                      # reserved
    # "data" chunk
    out += b"data" + struct.pack("<Q", data_size) + data

    with open(path, "wb") as fh:
        fh.write(out)
    return len(out)


if __name__ == "__main__":
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else "silence.dsf"
    n = write_dsf(target)
    print("wrote %s (%d bytes)" % (target, n))
