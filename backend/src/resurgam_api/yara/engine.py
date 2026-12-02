"""The YARA-X engine shipped with the backend image (ADR 0036 §2).

The image carries `yr` at `Settings.yara_engine_path`, downloaded at build
time with a pinned sha256 (backend/Dockerfile). The API uses it only to
compile-check rule sets; scans run `yr` inside the helper VM. The agent gets
the same binary from `GET /lab-agent/yara/engine`.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

ENGINE_VERSION = "1.25.0"
COMPILE_TIMEOUT_SECONDS = 600
MAX_ERROR_LENGTH = 4000

# `rule name`, `private rule name`, `global private rule name : tag`.
_RULE_RE = re.compile(r"^\s*(?:(?:private|global)\s+)*rule\s+[A-Za-z_][A-Za-z0-9_]*", re.MULTILINE)
_NAMESPACE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")


class YaraEngineMissing(Exception):
    pass


@dataclass
class CompileResult:
    ok: bool
    error: str | None = None


def count_rules(source: str) -> int:
    """Rules declared in `source` (comments and strings are not stripped, so a
    commented-out rule counts too -- good enough for a displayed figure)."""
    return len(_RULE_RE.findall(source))


def valid_namespace(namespace: str) -> bool:
    return bool(_NAMESPACE_RE.fullmatch(namespace))


def engine_path(configured: str) -> Path | None:
    path = Path(configured)
    return path if path.is_file() and os.access(path, os.X_OK) else None


@lru_cache(maxsize=4)
def _sha256_cached(path: str, mtime_ns: int, size: int) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def engine_sha256(path: Path) -> str:
    stat = path.stat()
    return _sha256_cached(str(path), stat.st_mtime_ns, stat.st_size)


def _clean_error(text: str, workdir: str) -> str:
    """The compiler's message without the temporary directory's path."""
    return text.replace(workdir + "/", "").strip()[:MAX_ERROR_LENGTH]


def compile_check(configured_path: str, sources: list[tuple[str, str]]) -> CompileResult:
    """Compiles `sources` ([(namespace, text)]) together with `yr compile`,
    each file in its own namespace (`yr compile [NAMESPACE:]RULES_PATH...`).
    The compiled output is thrown away: the helper compiles again with the
    same binary. Raises YaraEngineMissing when the image has no engine."""
    path = engine_path(configured_path)
    if path is None:
        raise YaraEngineMissing(configured_path)
    if not sources:
        return CompileResult(ok=True)
    with tempfile.TemporaryDirectory(prefix="resurgam-yara-") as workdir:
        arguments = []
        for namespace, text in sources:
            if not valid_namespace(namespace):
                return CompileResult(ok=False, error=f"Invalid namespace {namespace!r}.")
            file_path = os.path.join(workdir, f"{namespace}.yar")
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(text)
            arguments.append(f"{namespace}:{file_path}")
        try:
            result = subprocess.run(
                [str(path), "compile", "--output", os.path.join(workdir, "rules.yarc"), *arguments],
                capture_output=True,
                text=True,
                timeout=COMPILE_TIMEOUT_SECONDS,
                cwd=workdir,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CompileResult(ok=False, error=f"Compiling took longer than {COMPILE_TIMEOUT_SECONDS} seconds.")
        if result.returncode != 0:
            return CompileResult(
                ok=False, error=_clean_error(result.stderr or result.stdout or "yr compile failed", workdir)
            )
        return CompileResult(ok=True)
