# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
# MindIE is licensed under Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#         http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
# EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
# MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
# See the Mulan PSL v2 for more details.

import base64
import io
import os
import tempfile

import pytest
from PIL import Image

from motor.common.utils import image_utils


def _create_image_bytes(fmt: str, size=(100, 80)) -> bytes:
    """Create in-memory image bytes for a given format and size."""
    img = Image.new("RGB", size, color=(10, 20, 30))
    with io.BytesIO() as buf:
        img.save(buf, format=fmt)
        return buf.getvalue()


def test_parse_png_size():
    """Test that PNG size can be parsed from the image header."""
    w, h = 123, 45
    data = _create_image_bytes("PNG", size=(w, h))
    got_w, got_h = image_utils.parse_png_size(data)
    assert (got_w, got_h) == (w, h)


def test_parse_jpeg_size():
    """Test that JPEG size can be parsed from the image header."""
    w, h = 77, 99
    data = _create_image_bytes("JPEG", size=(w, h))
    got_w, got_h = image_utils.parse_jpeg_size(data)
    assert (got_w, got_h) == (w, h)


def test_parse_jpeg_size_invalid_raises():
    """Test that invalid JPEG data raises a ValueError."""
    with pytest.raises(ValueError):
        image_utils.parse_jpeg_size(b"not a jpeg")


def test_fast_get_hw_with_base64():
    """Test fast_get_hw by decoding a base64 data URI and reading dimensions via PIL."""
    w, h = 64, 48
    data = _create_image_bytes("JPEG", size=(w, h))
    b64 = base64.b64encode(data).decode("ascii")
    uri = f"data:image/jpeg;base64,{b64}"
    got_w, got_h = image_utils.fast_get_hw(uri)
    assert (got_w, got_h) == (w, h)


def test_get_hw_from_local_rejects_any_local_path():
    """Local image sources are rejected outright (arbitrary file read hardening)."""
    w, h = 31, 65
    data = _create_image_bytes("PNG", size=(w, h))
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        with open(path, "wb") as f:
            f.write(data)

        for target in (path, "file://" + path, "/etc/passwd", "../../etc/passwd"):
            with pytest.raises(ValueError):
                image_utils.get_hw_from_local(target)
    finally:
        os.remove(path)


def test_local_path_error_does_not_leak_target_state():
    """Rejections are indistinguishable: no file existence/type oracle."""
    messages = set()
    for target in ("/etc/passwd", "/no/such/file", "/tmp"):
        with pytest.raises(ValueError) as exc_info:
            image_utils.get_hw_from_local(target)
        messages.add(str(exc_info.value))
    assert len(messages) == 1


def test_get_mul_token_for_base64_and_local():
    """get_mul_token accepts data URIs and rejects local paths."""
    w, h = 100, 100
    data = _create_image_bytes("JPEG", size=(w, h))
    # base64
    b64 = base64.b64encode(data).decode("ascii")
    uri = f"data:image/jpeg;base64,{b64}"
    mul = image_utils.get_mul_token(uri)
    expected = ((h + 31) // 32) * ((w + 31) // 32)
    assert mul == expected

    # local file is rejected
    fd, path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        with open(path, "wb") as f:
            f.write(data)
        with pytest.raises(ValueError):
            image_utils.get_mul_token(path)
    finally:
        os.remove(path)


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_remote_image_has_a_workload_without_fetching(scheme):
    assert image_utils.get_mul_token(f"{scheme}://images.invalid/example.png") == 1


@pytest.mark.parametrize("source", ["https:///missing-host", "file:///tmp/image.png", "ftp://example.org/image.png"])
def test_unsupported_image_source_is_rejected(source):
    with pytest.raises(ValueError):
        image_utils.get_mul_token(source)
