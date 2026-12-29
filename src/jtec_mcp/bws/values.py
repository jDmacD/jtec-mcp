"""Pure helpers for the value-blind BWS tools: generating values and vetting
input files."""

from __future__ import annotations

import os
import secrets
import stat
import string

from jtec_mcp.errors import ToolError

ALPHABETS = {
    "alnum": string.ascii_letters + string.digits,
    "hex": "0123456789abcdef",
    "urlsafe": string.ascii_letters + string.digits + "-_",
}
MIN_LENGTH, MAX_LENGTH = 16, 256
MAX_FILE_BYTES = 64 * 1024


def generate(alphabet: str, length: int) -> str:
    if alphabet not in ALPHABETS:
        raise ToolError(f"alphabet must be one of {', '.join(ALPHABETS)}")
    if not MIN_LENGTH <= length <= MAX_LENGTH:
        raise ToolError(f"length must be between {MIN_LENGTH} and {MAX_LENGTH}")
    chars = ALPHABETS[alphabet]
    return "".join(secrets.choice(chars) for _ in range(length))


def read_input(path: str, allowed_dirs: list[str], keep_trailing_newline: bool = False) -> str:
    """Read a secret value from a file inside one of the allowed folders."""
    if not allowed_dirs:
        raise ToolError("no input_dirs configured for bws; file input is disabled")
    real = os.path.realpath(path)
    if not any(os.path.commonpath([real, d]) == d for d in allowed_dirs):
        raise ToolError(f"{path} is outside the allowed input folders: {', '.join(allowed_dirs)}")
    try:
        st = os.stat(real)
    except FileNotFoundError as e:
        raise ToolError(f"{path} does not exist") from e
    if not stat.S_ISREG(st.st_mode):
        raise ToolError(f"{path} is not a regular file")
    if st.st_size > MAX_FILE_BYTES:
        raise ToolError(f"{path} is larger than {MAX_FILE_BYTES} bytes")
    try:
        with open(real, encoding="utf-8") as f:
            value = f.read()
    except UnicodeDecodeError:
        # The decode error quotes a byte of the file.
        raise ToolError(f"{path} is not UTF-8 text") from None
    if not keep_trailing_newline and value.endswith("\n"):
        value = value[:-1]
        value = value.removesuffix("\r")
    if not value:
        raise ToolError(f"{path} is empty")
    return value
