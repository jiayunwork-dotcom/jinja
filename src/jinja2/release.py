"""Immutable, versioned template releases.

A release snapshots the source of every template listed in its manifest,
verifies the manifest digests, and compiles every snapshot with the
environment that published it.  Templates obtained from a release keep
using that release even after a newer one becomes active, so a render that
is already in progress can never mix two releases.

This module is an implementation detail of :meth:`Environment.publish` and
:attr:`Environment.active_release`.
"""

import hashlib
import typing as t
from types import CodeType
from types import MappingProxyType

from .bccache import Bucket
from .bccache import BytecodeCache
from .exceptions import TemplateNotFound
from .exceptions import TemplateReleaseManifestError
from .exceptions import TemplateReleaseVersionError
from .loaders import BaseLoader
from .utils import internalcode

if t.TYPE_CHECKING:
    from .environment import Environment
    from .environment import Template

_HEX_DIGITS = frozenset("0123456789abcdef")


class _ReleaseLoader(BaseLoader):
    """A loader that serves an immutable snapshot of verified sources.

    Every template loaded through a release goes through this loader,
    so ``include``, ``extends`` and ``import`` can only resolve names
    present in that release's manifest.  The loader also holds the code
    objects produced while validating the release.
    """

    def __init__(
        self,
        sources: t.Mapping[str, t.Tuple[str, t.Optional[str]]],
        codes: t.Mapping[str, CodeType],
    ) -> None:
        self.sources = dict(sources)
        self.codes = dict(codes)
        # Assigned by publish() right after the release exists.
        self.release: t.Optional[TemplateRelease] = None

    def get_source(
        self, environment: "Environment", template: str
    ) -> t.Tuple[str, t.Optional[str], t.Optional[t.Callable[[], bool]]]:
        try:
            source, filename = self.sources[template]
        except KeyError:
            raise TemplateNotFound(template) from None

        # The snapshot is immutable.  A template from this release never
        # becomes out of date, even if the file is replaced or removed.
        return source, filename, None

    def list_templates(self) -> t.List[str]:
        return sorted(self.sources)

    @internalcode
    def load(
        self,
        environment: "Environment",
        name: str,
        globals: t.Optional[t.MutableMapping[str, t.Any]] = None,
    ) -> "Template":
        if globals is None:
            globals = {}

        source, filename, uptodate = self.get_source(environment, name)
        bcc = environment.bytecode_cache
        bucket: t.Optional[Bucket] = None
        code: t.Optional[CodeType] = None

        if bcc is not None:
            bucket = bcc.get_bucket(environment, name, filename, source)
            code = bucket.code

        # The source compiled successfully during publish().  Use that code
        # when the bytecode cache has no entry, so rendering never depends
        # on the loader or on recompiling the snapshot.
        if code is None:
            code = self.codes[name]

        if bcc is not None and bucket is not None and bucket.code is None:
            bucket.code = code
            bcc.set_bucket(bucket)

        template = environment.template_class.from_code(
            environment, code, globals, uptodate
        )
        # Tag the template so it can be recognised when passed back into
        # ``get_template``/``select_template``.  The template object cache
        # key contains this release-private loader, so cached templates
        # carry the correct tag too.
        template._release = self.release
        return template


class _ScopedBytecodeCache(BytecodeCache):
    """Prefix every cache key so entries are private to one release.

    The underlying bytecode cache may be shared by multiple environments
    and by multiple releases of one environment.  Only entries written by
    the same environment and release are ever read back.
    """

    def __init__(self, backend: BytecodeCache, scope: str) -> None:
        self.backend = backend
        self.scope = scope

    def _scoped_name(self, name: str) -> str:
        return f"{self.scope}\x00{name}"

    def get_bucket(
        self,
        environment: "Environment",
        name: str,
        filename: t.Optional[t.Union[str]],
        source: str,
    ) -> Bucket:
        return self.backend.get_bucket(
            environment, self._scoped_name(name), filename, source
        )

    def set_bucket(self, bucket: Bucket) -> None:
        self.backend.set_bucket(bucket)

    def load_bytecode(self, bucket: Bucket) -> None:
        self.backend.load_bytecode(bucket)

    def dump_bytecode(self, bucket: Bucket) -> None:
        self.backend.dump_bytecode(bucket)


class TemplateRelease:
    """A successfully published, immutable set of templates.

    Instances are created by :meth:`Environment.publish`.  A release owns a
    private view of the environment whose loader only exposes the names in
    :attr:`manifest`.  Templates it produces keep a reference to this
    release, so they continue to use it for the rest of their lifetime.
    """

    def __init__(
        self,
        version: str,
        manifest: t.Mapping[str, str],
        environment: "Environment",
    ) -> None:
        self.version = version
        self._manifest: t.Dict[str, str] = dict(manifest)
        self._environment = environment

    @property
    def manifest(self) -> t.Mapping[str, str]:
        """The verified name to SHA-256 digest mapping for this release."""
        return MappingProxyType(self._manifest)

    @property
    def templates(self) -> t.Tuple[str, ...]:
        """The template names included in this release."""
        return tuple(sorted(self._manifest))

    @property
    def environment(self) -> "Environment":
        """The environment view bound to this release."""
        return self._environment

    def __repr__(self) -> str:
        count = len(self._manifest)
        return f"<{type(self).__name__} {self.version!r} ({count} templates)>"


def _check_version(version: t.Any) -> str:
    if not isinstance(version, str) or not version:
        raise TemplateReleaseVersionError(
            "A release version must be a non-empty string."
        )

    return version


def _check_manifest(manifest: t.Any) -> t.Dict[str, str]:
    if not isinstance(manifest, t.Mapping):
        raise TemplateReleaseManifestError("The manifest must be a mapping.")

    normalized: t.Dict[str, str] = {}

    for name, digest in manifest.items():
        if not isinstance(name, str) or not name:
            raise TemplateReleaseManifestError(
                "Manifest template names must be non-empty strings."
            )

        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or not _HEX_DIGITS.issuperset(digest.lower())
        ):
            raise TemplateReleaseManifestError(
                f"The manifest digest for {name!r} must be a 64 character"
                " hexadecimal SHA-256 value."
            )

        normalized[name] = digest.lower()

    return normalized


def _source_digest(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _make_release_environment(
    environment: "Environment",
    sources: t.Mapping[str, t.Tuple[str, t.Optional[str]]],
    codes: t.Mapping[str, CodeType],
    scope: str,
) -> "Environment":
    """Create the private environment view used by one release."""
    bytecode_cache = environment.bytecode_cache

    if bytecode_cache is not None:
        bytecode_cache = _ScopedBytecodeCache(bytecode_cache, scope)

    loader = _ReleaseLoader(sources, codes)
    release_env = environment.overlay(loader=loader, bytecode_cache=bytecode_cache)

    # The release environment is an immutable snapshot.  It must not route
    # lookups back through the root environment's active release.
    release_env.releases_enabled = False
    release_env._release = None
    release_env._active_release = None
    # Share the root environment's template object cache.  Keys contain the
    # release-private loader, so entries from different releases and from
    # the default (non-release) loader never collide.
    release_env.cache = environment.cache
    release_env._release_lock = environment._release_lock
    release_env._release_token = environment._release_token

    return release_env


def publish(
    environment: "Environment", version: t.Any, manifest: t.Any
) -> TemplateRelease:
    """Validate and atomically activate a new release."""
    if not environment.releases_enabled:
        from .exceptions import TemplateReleaseNotEnabledError

        raise TemplateReleaseNotEnabledError(
            "Template releases are not enabled for this environment."
        )

    version = _check_version(version)
    normalized_manifest = _check_manifest(manifest)

    # Fast failure for an already used version without doing any work.
    with environment._release_lock:
        if version in environment._used_release_versions:
            raise TemplateReleaseVersionError(
                f"Release version {version!r} has already been used."
            )

    loader = environment.loader

    if normalized_manifest and loader is None:
        raise TemplateReleaseManifestError(
            "A loader is required to publish a non-empty release."
        )

    sources: t.Dict[str, t.Tuple[str, t.Optional[str]]] = {}
    codes: t.Dict[str, CodeType] = {}

    # Nothing below changes observable state.  If any template cannot be
    # read, does not match its digest, or fails to compile, the active
    # release and all template lookups stay exactly as they were.
    for name, expected_digest in normalized_manifest.items():
        source, filename, _ = loader.get_source(environment, name)  # type: ignore[union-attr]

        if not isinstance(source, str):
            raise TemplateReleaseManifestError(
                f"The loader returned non-text source for {name!r}."
            )

        actual_digest = _source_digest(source)

        if actual_digest != expected_digest:
            raise TemplateReleaseManifestError(
                f"Manifest digest mismatch for {name!r}: expected"
                f" {expected_digest}, got {actual_digest}."
            )

        # Compile with the publishing environment's configuration.  This
        # code is reused by the release loader.
        codes[name] = environment.compile(source, name, filename)
        sources[name] = (source, filename)

    scope = f"{environment._release_token}/{version}"
    release_env = _make_release_environment(environment, sources, codes, scope)
    release = TemplateRelease(version, normalized_manifest, release_env)
    assert isinstance(release_env.loader, _ReleaseLoader)
    release_env.loader.release = release
    release_env._release = release

    with environment._release_lock:
        # Another publisher may have used this version while we validated.
        if version in environment._used_release_versions:
            raise TemplateReleaseVersionError(
                f"Release version {version!r} has already been used."
            )

        # Populate the configured bytecode cache for this release before
        # activation.  If the cache raises, activation does not happen and
        # the previous release remains current.
        _prime_bytecode_cache(release_env)

        environment._active_release = release
        environment._used_release_versions.add(version)

    return release


def _prime_bytecode_cache(environment: "Environment") -> None:
    bcc = environment.bytecode_cache

    if bcc is None:
        return

    loader = environment.loader
    assert isinstance(loader, _ReleaseLoader)

    for name in loader.sources:
        source, filename = loader.sources[name]
        bucket = bcc.get_bucket(environment, name, filename, source)

        if bucket.code is None:
            bucket.code = loader.codes[name]
            bcc.set_bucket(bucket)
