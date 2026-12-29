"""Damaged capsules found by random damage: refused cleanly, never a traceback."""

import gzip
import random
import tarfile

import pytest
from click.testing import CliRunner

from marqov_capsule.archive import pack_capsule, payload_digest, unpack_capsule
from marqov_capsule.builder import CapsuleBuilder
from marqov_capsule.cli.main import cli
from marqov_capsule.verifier import CapsuleVerifier

REQUIREMENTS = {"paradigm": ["gate-based"], "max_qubit_count": 2}


def _sealed(tmp_path):
    d = tmp_path / "cap"
    d.mkdir()
    # Compressible, so damage to the archive lands inside a Huffman-coded block.
    r = random.Random(0)
    (d / "payload.bin").write_text(" ".join(str(r.randrange(10**6)) for _ in range(5000)))
    CapsuleBuilder().start_capsule(name="cap", requirements=REQUIREMENTS).seal(d)
    return d


def _run_cleanly(args):
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(
        result.exception
    )


# --- lifecycle_state that is not a string ------------------------------------


@pytest.mark.parametrize("state", ["{}", "[]", "{sealed: 1}", "[sealed]"])
def test_unhashable_lifecycle_state_fails_verification(state, tmp_path):
    d = _sealed(tmp_path)
    manifest = d / "capsule.yaml"
    text = manifest.read_text(encoding="utf-8")
    assert "lifecycle_state: sealed" in text
    manifest.write_text(
        text.replace("lifecycle_state: sealed", f"lifecycle_state: {state}"), encoding="utf-8"
    )
    result = CapsuleVerifier.verify_integrity(d)
    assert result["status"] == "fail"
    assert any("lifecycle_state" in e for e in result["errors"])
    _run_cleanly(["verify", str(d)])


@pytest.mark.parametrize("state", [{}, []])
def test_derive_refuses_an_unhashable_lifecycle_state(state):
    with pytest.raises(ValueError, match="sealed or archived"):
        CapsuleBuilder.derive({"lifecycle_state": state})


# --- archives whose damage surfaces outside OSError and TarError --------------

HUGE = b"\x80" + b"\x7f" * 11  # a base-256 number far past 64 bits


def _set_header_field(tar: bytes, name: bytes, offset: int, value: bytes) -> bytes:
    """Overwrite one field of the member called ``name`` and repair its checksum."""
    data = bytearray(tar)
    start = next(
        i for i in range(0, len(data), 512) if data[i : i + 100].rstrip(b"\0").rstrip(b"/") == name
    )
    data[start + offset : start + offset + len(value)] = value
    data[start + 148 : start + 156] = b" " * 8
    data[start + 148 : start + 156] = b"%06o\0 " % sum(data[start : start + 512])
    return bytes(data)


def _oversized_long_name(tar: bytes) -> bytes:
    """Make the first member a GNU long-name record whose length is far past 64 bits."""
    return _set_header_field(_set_header_field(tar, b"cap", 124, HUGE), b"cap", 156, b"L")


DAMAGE = {
    "mtime-of-directory": lambda raw: gzip.compress(
        _set_header_field(gzip.decompress(raw), b"cap", 136, HUGE)
    ),
    "mtime-of-file": lambda raw: gzip.compress(
        _set_header_field(gzip.decompress(raw), b"cap/payload.bin", 136, HUGE)
    ),
    "size-of-long-name": lambda raw: gzip.compress(_oversized_long_name(gzip.decompress(raw))),
    "size-of-file": lambda raw: gzip.compress(
        _set_header_field(gzip.decompress(raw), b"cap/payload.bin", 124, HUGE)
    ),
    "member-named-dot": lambda raw: gzip.compress(
        _set_header_field(gzip.decompress(raw), b"cap/payload.bin", 0, b".".ljust(100, b"\0"))
    ),
}


@pytest.fixture(params=DAMAGE)
def damaged(request, tmp_path):
    archive = pack_capsule(_sealed(tmp_path), tmp_path / "good.capsule")
    path = tmp_path / "bad.capsule"
    path.write_bytes(DAMAGE[request.param](archive.read_bytes()))
    return path


def test_damaged_archive_is_a_value_error_and_writes_nothing(damaged, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError):
        unpack_capsule(damaged, out)
    assert list(out.iterdir()) == []


@pytest.mark.parametrize("command", ["verify", "unpack"])
def test_cli_exits_1_cleanly_on_damaged_archive(command, damaged, tmp_path):
    args = [command, str(damaged)]
    if command == "unpack":
        args += ["-o", str(tmp_path / "out")]
    _run_cleanly(args)


def test_corrupt_compressed_data_is_refused_or_fails_verification(tmp_path):
    """Damage anywhere in the stream: unpack may only raise ValueError, and whatever
    it does manage to unpack must fail verification."""
    good = pack_capsule(_sealed(tmp_path), tmp_path / "good.capsule").read_bytes()
    bad = tmp_path / "bad.capsule"
    refused = 0
    for seed in range(300):
        r = random.Random(seed)
        data = bytearray(good)
        # The last quarter is left alone: damage to trailing padding changes nothing.
        for _ in range(3):
            data[r.randrange(20, len(data) * 3 // 4)] ^= r.randrange(1, 256)
        bad.write_bytes(data)
        try:
            restored = unpack_capsule(bad, tmp_path / f"out-{seed}")
        except ValueError:
            refused += 1
        else:
            assert CapsuleVerifier.verify_integrity(restored)["status"] == "fail", seed
    assert refused  # the damage did reach the reader


def test_payload_digest_of_damaged_archive_raises_only_value_error(damaged):
    try:
        payload_digest(damaged)
    except ValueError:
        pass  # refusing is right; a readable .checksums behind a bad timestamp is too


def test_ordinary_nonzero_mtime_still_unpacks(tmp_path):
    archive = pack_capsule(_sealed(tmp_path), tmp_path / "good.capsule")
    stamped = _set_header_field(
        gzip.decompress(archive.read_bytes()), b"cap/payload.bin", 136, b"%011o\0" % 1_700_000_000
    )
    path = tmp_path / "stamped.capsule"
    path.write_bytes(gzip.compress(stamped))
    with tarfile.open(path) as tf:
        assert tf.getmember("cap/payload.bin").mtime == 1_700_000_000
    restored = unpack_capsule(path, tmp_path / "out")
    assert CapsuleVerifier.verify_integrity(restored)["status"] == "pass"
