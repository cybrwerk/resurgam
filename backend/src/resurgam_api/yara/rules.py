"""YARA rule sets (ADR 0036 §2): YARA Forge and uploaded rules, compile-checked
and stored as immutable sets. RESURGAM ships no rules of its own."""

from __future__ import annotations

import gzip
import hashlib
import io
import re
import tarfile
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from resurgam_api.models.yara import YaraRuleset, YaraSettings
from resurgam_api.yara.engine import ENGINE_VERSION, compile_check, count_rules

FORGE_NAMESPACE = "forge"
FORGE_PACKAGES = ("core", "extended")
FORGE_URL = "https://github.com/YARAHQ/yara-forge/releases/latest/download/yara-forge-rules-{package}.zip"
FORGE_MEMBER = "packages/{package}/yara-rules-{package}.yar"
FORGE_UPDATE_INTERVAL = timedelta(days=7)
MAX_FORGE_ZIP_BYTES = 64 * 1024 * 1024
MAX_RULE_FILE_BYTES = 64 * 1024 * 1024
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
MAX_SOURCES = 32
_FORGE_TAG_RE = re.compile(r"/releases/download/([A-Za-z0-9._-]{1,40})/")
_UPLOAD_STEM_RE = re.compile(r"[^a-z0-9_]+")


class RulesError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def get_settings(db: Session, *, for_update: bool = False) -> YaraSettings:
    query = db.query(YaraSettings).filter_by(id=1)
    if for_update:
        query = query.with_for_update()
    row = query.one_or_none()
    if row is None:
        row = YaraSettings(id=1)
        db.add(row)
        db.flush()
    return row


def active_ruleset(db: Session) -> YaraRuleset | None:
    return db.query(YaraRuleset).order_by(YaraRuleset.created_at.desc(), YaraRuleset.id).first()


@dataclass
class Source:
    namespace: str
    text: str
    meta: dict


def _bundle(sources: list[Source]) -> tuple[bytes, str]:
    """A deterministic gzip'd tar (`<namespace>.yar` each) and the set's sha256
    over namespaces and contents -- the same rules always give the same id."""
    digest = hashlib.sha256()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for source in sorted(sources, key=lambda s: s.namespace):
            data = source.text.encode("utf-8")
            digest.update(source.namespace.encode() + b"\0" + hashlib.sha256(data).digest())
            info = tarfile.TarInfo(f"{source.namespace}.yar")
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return gzip.compress(raw.getvalue(), mtime=0), digest.hexdigest()


def read_sources(ruleset: YaraRuleset | None) -> list[Source]:
    if ruleset is None:
        return []
    meta = {m["namespace"]: m for m in ruleset.sources}
    found = []
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(ruleset.bundle)), mode="r") as tar:
        for member in tar.getmembers():
            namespace = member.name.removesuffix(".yar")
            if not member.isfile() or namespace not in meta:
                continue
            handle = tar.extractfile(member)
            found.append(Source(namespace, handle.read().decode("utf-8"), dict(meta[namespace])))
    return found


def _store(
    db: Session, engine_path: str, sources: list[Source], *, change: str, user_id: uuid.UUID | None
) -> YaraRuleset:
    result = compile_check(engine_path, [(s.namespace, s.text) for s in sources])
    if not result.ok:
        raise RulesError("yara_rules_do_not_compile", result.error or "The rules do not compile.")
    bundle, sha256 = _bundle(sources)
    ruleset = YaraRuleset(
        sha256=sha256,
        bundle=bundle,
        sources=[s.meta for s in sorted(sources, key=lambda s: s.namespace)],
        rule_count=sum(int(s.meta.get("rule_count") or 0) for s in sources),
        engine_version=ENGINE_VERSION,
        change=change,
        created_by_user_id=user_id,
        created_at=datetime.now(UTC),
    )
    db.add(ruleset)
    db.flush()
    return ruleset


def _source_meta(namespace: str, name: str, kind: str, text: str, user: str | None, **extra) -> dict:
    data = text.encode("utf-8")
    return {
        "namespace": namespace,
        "name": name,
        "kind": kind,
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "rule_count": count_rules(text),
        "added_at": datetime.now(UTC).isoformat(),
        "added_by": user,
        **extra,
    }


def upload_namespace(filename: str) -> str:
    stem = filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = stem.rsplit(".", 1)[0] if "." in stem else stem
    cleaned = _UPLOAD_STEM_RE.sub("_", stem.lower()).strip("_")[:40] or "rules"
    return f"own_{cleaned}"


def add_upload(
    db: Session,
    engine_path: str,
    *,
    filename: str,
    content: bytes,
    user_id: uuid.UUID,
    user_label: str | None,
) -> YaraRuleset:
    if len(content) > MAX_UPLOAD_BYTES:
        raise RulesError("yara_rules_too_large", f"A rule file may be at most {MAX_UPLOAD_BYTES // 1024 // 1024} MiB.")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise RulesError("yara_rules_not_text", "The rule file is not UTF-8 text.") from None
    if count_rules(text) == 0:
        raise RulesError("yara_rules_empty", "The file contains no YARA rule.")
    namespace = upload_namespace(filename)
    sources = [s for s in read_sources(active_ruleset(db)) if s.namespace != namespace]
    if len(sources) >= MAX_SOURCES:
        raise RulesError("yara_too_many_sources", f"At most {MAX_SOURCES} rule files.")
    sources.append(Source(namespace, text, _source_meta(namespace, filename[:200], "upload", text, user_label)))
    return _store(db, engine_path, sources, change="upload", user_id=user_id)


def remove_source(db: Session, engine_path: str, namespace: str, *, user_id: uuid.UUID | None) -> YaraRuleset:
    current = read_sources(active_ruleset(db))
    remaining = [s for s in current if s.namespace != namespace]
    if len(remaining) == len(current):
        raise RulesError("not_found", "No rule file with this namespace.")
    return _store(db, engine_path, remaining, change="removal", user_id=user_id)


@dataclass
class ForgeDownload:
    release: str | None
    text: str


def download_forge(package: str, *, client: httpx.Client | None = None) -> ForgeDownload:
    """The newest YARA Forge package from its GitHub release (over TLS; the
    project publishes no signatures). Reads only the package's one `.yar`."""
    if package not in FORGE_PACKAGES:
        raise RulesError("yara_forge_package", f"Unknown YARA Forge package {package!r}.")
    own_client = client is None
    client = client or httpx.Client(timeout=120, follow_redirects=True)
    try:
        body = bytearray()
        with client.stream("GET", FORGE_URL.format(package=package)) as response:
            if response.status_code != 200:
                raise RulesError("yara_forge_download", f"GitHub answered HTTP {response.status_code}.")
            # GitHub redirects twice: to /releases/download/<tag>/... and then
            # to its asset CDN, whose URL carries no tag. Search the whole chain.
            chain = [str(r.url) for r in response.history] + [str(response.url)]
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > MAX_FORGE_ZIP_BYTES:
                    raise RulesError("yara_forge_download", "The YARA Forge download is unexpectedly large.")
    except httpx.HTTPError as exc:
        raise RulesError("yara_forge_download", f"Downloading YARA Forge failed: {exc}") from exc
    finally:
        if own_client:
            client.close()
    match = next((m for m in (_FORGE_TAG_RE.search(url) for url in chain) if m), None)
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(body))) as archive:
            info = archive.getinfo(FORGE_MEMBER.format(package=package))
            if info.file_size > MAX_RULE_FILE_BYTES:
                raise RulesError("yara_forge_download", "The YARA Forge rule file is unexpectedly large.")
            text = archive.read(info).decode("utf-8")
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError) as exc:
        raise RulesError("yara_forge_download", f"The YARA Forge package is not what was expected: {exc}") from exc
    return ForgeDownload(release=match.group(1) if match else None, text=text)


def apply_forge(
    db: Session,
    engine_path: str,
    settings: YaraSettings,
    *,
    user_id: uuid.UUID | None,
    user_label: str | None,
    download=download_forge,
    now: datetime | None = None,
) -> YaraRuleset | None:
    """Loads the configured Forge package into a new rule set (or removes it when
    the package is `off`). Returns the new set, or None when nothing changed.
    Records the check time and any error on `settings`; raises RulesError too."""
    now = now or datetime.now(UTC)
    current = read_sources(active_ruleset(db))
    others = [s for s in current if s.namespace != FORGE_NAMESPACE]
    existing = next((s for s in current if s.namespace == FORGE_NAMESPACE), None)
    if settings.forge_package == "off":
        if existing is None:
            return None
        settings.forge_release = None
        return _store(db, engine_path, others, change="removal", user_id=user_id)
    settings.forge_checked_at = now
    try:
        fetched = download(settings.forge_package)
        meta = _source_meta(
            FORGE_NAMESPACE,
            f"YARA Forge {settings.forge_package}",
            "forge",
            fetched.text,
            user_label,
            forge_release=fetched.release,
            forge_package=settings.forge_package,
        )
        if existing is not None and existing.meta.get("sha256") == meta["sha256"]:
            settings.forge_error = None
            settings.forge_release = fetched.release
            return None
        ruleset = _store(
            db,
            engine_path,
            [*others, Source(FORGE_NAMESPACE, fetched.text, meta)],
            change="forge_update",
            user_id=user_id,
        )
    except RulesError as exc:
        settings.forge_error = exc.message
        raise
    settings.forge_error = None
    settings.forge_release = fetched.release
    return ruleset


def forge_update_due(settings: YaraSettings, now: datetime) -> bool:
    if settings.forge_package == "off" or not settings.forge_auto_update:
        return False
    return settings.forge_checked_at is None or now - settings.forge_checked_at >= FORGE_UPDATE_INTERVAL
