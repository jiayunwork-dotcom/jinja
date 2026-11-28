import asyncio
import hashlib
import threading

import pytest
import trio

from jinja2 import DictLoader
from jinja2 import Environment
from jinja2 import Template
from jinja2 import TemplateNotFound
from jinja2 import TemplateRelease
from jinja2 import TemplateReleaseError
from jinja2 import TemplateReleaseManifestError
from jinja2 import TemplateReleaseMismatchError
from jinja2 import TemplateReleaseNotEnabledError
from jinja2 import TemplateReleaseVersionError
from jinja2 import TemplatesNotFound
from jinja2 import TemplateSyntaxError
from jinja2.bccache import BytecodeCache


def digest(source):
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def manifest(mapping):
    return {name: digest(source) for name, source in mapping.items()}


def _asyncio_run(async_fn, *args):
    return asyncio.run(async_fn(*args))


@pytest.fixture(params=[_asyncio_run, trio.run], ids=["asyncio", "trio"])
def run_async_fn(request):
    return request.param


class RecordingBytecodeCache(BytecodeCache):
    def __init__(self):
        self.store = {}
        self.reads = []
        self.writes = []

    def load_bytecode(self, bucket):
        self.reads.append(bucket.key)

        if bucket.key in self.store:
            bucket.bytecode_from_string(self.store[bucket.key])

    def dump_bytecode(self, bucket):
        self.writes.append(bucket.key)
        self.store[bucket.key] = bucket.bytecode_to_string()


class TestReleasesOptIn:
    def test_disabled_by_default(self):
        env = Environment(loader=DictLoader({"a": "A"}))

        with pytest.raises(TemplateReleaseNotEnabledError):
            env.publish("v1", {"a": digest("A")})

        assert env.get_template("a").render() == "A"

    def test_publish_requires_enabled_environment(self):
        env = Environment(releases_enabled=False)

        with pytest.raises(TemplateReleaseNotEnabledError):
            env.publish("v1", {})

        assert env.used_release_versions == frozenset()

    def test_no_lookup_before_first_publish(self):
        env = Environment(loader=DictLoader({"a": "A"}), releases_enabled=True)

        with pytest.raises(TemplateNotFound):
            env.get_template("a")

        with pytest.raises(TemplatesNotFound):
            env.select_template(["a", "b"])

        with pytest.raises(RuntimeError):
            assert env.active_release is not None

        # In-memory templates do not depend on a loader or a release.
        assert env.from_string("{{ 1 + 1 }}").render() == "2"

    def test_normal_environment_is_unchanged(self):
        env = Environment(loader=DictLoader({"a": "A"}))

        assert env.get_template("a").render() == "A"
        assert env.used_release_versions == frozenset()


class TestPublishValidation:
    def make_env(self, mapping):
        return Environment(loader=DictLoader(mapping), releases_enabled=True)

    @pytest.mark.parametrize("version", ["", None, 1, b"v1", ["v1"]])
    def test_invalid_version(self, version):
        env = self.make_env({"a": "A"})

        with pytest.raises(TemplateReleaseVersionError):
            env.publish(version, {"a": digest("A")})

    def test_empty_manifest_is_allowed(self):
        env = self.make_env({"a": "A"})
        release = env.publish("v1", {})

        assert release.templates == ()
        with pytest.raises(TemplateNotFound):
            env.get_template("a")

    def test_manifest_must_be_mapping(self):
        env = self.make_env({"a": "A"})

        with pytest.raises(TemplateReleaseManifestError):
            env.publish("v1", [("a", digest("A"))])

    @pytest.mark.parametrize(
        "bad_digest",
        ["", "abc", "z" * 64, digest("A")[:-1], digest("A") + "0"],
    )
    def test_manifest_digest_format(self, bad_digest):
        env = self.make_env({"a": "A"})

        with pytest.raises(TemplateReleaseManifestError):
            env.publish("v1", {"a": bad_digest})

    def test_digest_is_case_insensitive_hex(self):
        env = self.make_env({"a": "A"})
        release = env.publish("v1", {"a": digest("A").upper()})

        assert release.manifest["a"] == digest("A")
        assert env.get_template("a").render() == "A"

    def test_digest_counts_utf8_bytes(self):
        env = self.make_env({"a": "héllo ☃"})
        release = env.publish("v1", {"a": digest("héllo ☃")})

        assert release.version == "v1"
        assert env.get_template("a").render() == "héllo ☃"

    def test_digest_mismatch_keeps_current_release(self):
        mapping = {"a": "A"}
        env = self.make_env(mapping)
        env.publish("v1", {"a": digest("A")})
        before = env.get_template("a")

        with pytest.raises(TemplateReleaseManifestError):
            env.publish("v2", {"a": digest("something else")})

        assert env.active_release.version == "v1"
        assert env.used_release_versions == frozenset({"v1"})
        assert env.get_template("a") is before
        # The failed version was not consumed and can be retried.
        env.publish("v2", {"a": digest("A")})
        assert env.active_release.version == "v2"

    def test_missing_source_keeps_current_release(self):
        env = self.make_env({"a": "A"})
        env.publish("v1", {"a": digest("A")})

        with pytest.raises(TemplateNotFound):
            env.publish("v2", {"a": digest("A"), "missing": digest("x")})

        assert env.active_release.version == "v1"
        assert env.used_release_versions == frozenset({"v1"})

    def test_compile_error_keeps_current_release(self):
        mapping = {"a": "A", "broken": "{% if %}"}
        env = self.make_env(mapping)
        env.publish("v1", {"a": digest("A")})

        with pytest.raises(TemplateSyntaxError):
            env.publish("v2", manifest(mapping))

        assert env.active_release.version == "v1"
        assert env.used_release_versions == frozenset({"v1"})

    def test_failed_publish_does_not_leak_partial_templates(self):
        mapping = {"a": "A", "b": "B"}
        env = self.make_env(mapping)
        env.publish("v1", {"a": digest("A")})

        with pytest.raises(TemplateReleaseManifestError):
            env.publish("v2", {"a": digest("A"), "b": digest("nope")})

        assert env.get_template("a").render() == "A"
        with pytest.raises(TemplateNotFound):
            env.get_template("b")
        assert env.used_release_versions == frozenset({"v1"})

    def test_used_version_cannot_be_reused(self):
        env = self.make_env({"a": "A"})
        env.publish("v1", {"a": digest("A")})

        with pytest.raises(TemplateReleaseVersionError):
            env.publish("v1", {"a": digest("A")})

        with pytest.raises(TemplateReleaseVersionError):
            env.publish("v1", {})

        assert env.active_release.version == "v1"

    def test_release_metadata(self):
        mapping = {"b": "B", "a": "A"}
        env = self.make_env(mapping)
        release = env.publish("v1", manifest(mapping))

        assert isinstance(release, TemplateRelease)
        assert release.version == "v1"
        assert release.templates == ("a", "b")
        assert release.manifest["a"] == digest("A")
        assert env.active_release is release
        assert env.used_release_versions == frozenset({"v1"})

        with pytest.raises(TypeError):
            release.manifest["c"] = digest("C")

    def test_exceptions_share_a_base(self):
        assert issubclass(TemplateReleaseNotEnabledError, TemplateReleaseError)
        assert issubclass(TemplateReleaseVersionError, TemplateReleaseError)
        assert issubclass(TemplateReleaseManifestError, TemplateReleaseError)
        assert issubclass(TemplateReleaseMismatchError, TemplateReleaseError)


class TestReleaseSnapshot:
    def test_templates_are_pinned_to_their_release(self):
        mapping = {"a": "one"}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))
        old = env.get_template("a")

        mapping["a"] = "two"
        env.publish("v2", manifest(mapping))
        new = env.get_template("a")

        assert old.render() == "one"
        assert new.render() == "two"
        assert old is not new
        assert env.get_template("a") is new

    def test_snapshot_survives_deleted_source(self):
        class DisappearingLoader(DictLoader):
            def get_source(self, environment, template):
                if template not in self.mapping:
                    raise TemplateNotFound(template)
                return super().get_source(environment, template)

        loader = DisappearingLoader({"a": "A", "p": "P"})
        env = Environment(loader=loader, releases_enabled=True)
        env.publish("v1", manifest(loader.mapping))
        template = env.get_template("a")

        del loader.mapping["a"]
        del loader.mapping["p"]

        assert template.render() == "A"
        assert env.get_template("a").render() == "A"

    def test_unlisted_template_is_not_visible(self):
        env = Environment(
            loader=DictLoader({"a": "A", "unlisted": "U"}),
            releases_enabled=True,
        )
        env.publish("v1", {"a": digest("A")})

        assert env.get_template("a").render() == "A"
        with pytest.raises(TemplateNotFound):
            env.get_template("unlisted")

    def test_include_extends_import_use_release_manifest(self):
        mapping = {
            "page": (
                '{% extends "base" %}{% block body %}'
                '{% include "part" %}|{% import "mac" as m %}{{ m.greet() }}'
                "{% endblock %}"
            ),
            "base": "BASE[{% block body %}{% endblock %}]",
            "part": "PART",
            "mac": "{% macro greet() %}HI{% endmacro %}",
        }
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))
        page = env.get_template("page")
        assert page.render() == "BASE[PART|HI]"

        # Mutating the underlying loader must not affect the release.
        mapping["part"] = "NEWPART"

        assert page.render() == "BASE[PART|HI]"
        assert env.get_template("page").render() == "BASE[PART|HI]"

    def test_missing_include_target_raises(self):
        mapping = {"a": '{% include "missing" %}'}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))

        with pytest.raises(TemplateNotFound):
            env.get_template("a").render()

    def test_include_target_must_be_in_manifest(self):
        mapping = {"a": '{% include "b" %}', "b": "B"}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", {"a": digest(mapping["a"])})

        # "b" is loadable by the original loader, but is not in the
        # release manifest, so the release must not see it.
        with pytest.raises(TemplateNotFound):
            env.get_template("a").render()

        # The same is true of extends and import.
        for source in ('{% extends "b" %}', '{% import "b" as m %}'):
            mapping["a"] = source
            env.publish(f"v-{source}", {"a": digest(source)})

            with pytest.raises(TemplateNotFound):
                env.get_template("a").render()

    def test_compile_uses_environment_configuration(self):
        mapping = {"a": "[[ value ]]"}

        default_env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        default_env.publish("v1", manifest(mapping))
        # Under the default delimiters this is plain text.
        assert default_env.get_template("a").render(value=42) == "[[ value ]]"

        env = Environment(
            loader=DictLoader(mapping),
            releases_enabled=True,
            variable_start_string="[[",
            variable_end_string="]]",
        )
        env.publish("v1", manifest(mapping))
        # The release compiled with the publishing environment's delimiters.
        assert env.get_template("a").render(value=42) == "42"

    def test_ignore_missing_still_works(self):
        mapping = {"a": '{% include "missing" ignore missing %}OK'}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))

        assert env.get_template("a").render() == "OK"

    def test_select_template_falls_back(self):
        mapping = {"a": '{% include ["missing", "present"] %}', "present": "P"}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))
        mapping["present"] = "NOT-IN-RELEASE"

        assert env.get_template("a").render() == "P"

        with pytest.raises(TemplatesNotFound):
            env.select_template(["missing", "also-missing"])

    def test_release_environment_property(self):
        mapping = {"a": "A"}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        release = env.publish("v1", manifest(mapping))

        assert release.environment.get_template("a").render() == "A"
        assert release.environment.get_template("a")._release is release


class TestTemplateObjectReferences:
    def make_env(self):
        return Environment(loader=DictLoader({"a": "A"}), releases_enabled=True)

    def test_same_release_object_is_accepted(self):
        env = self.make_env()
        env.publish("v1", {"a": digest("A")})
        template = env.get_template("a")

        assert env.get_template(template) is template
        assert env.select_template([template]) is template
        assert env.get_or_select_template(template) is template
        assert env.get_or_select_template([template]) is template

    def test_object_from_previous_release_is_rejected(self):
        env = self.make_env()
        env.publish("v1", {"a": digest("A")})
        old = env.get_template("a")
        env.publish("v2", {"a": digest("A")})

        with pytest.raises(TemplateReleaseMismatchError):
            env.get_template(old)

        with pytest.raises(TemplateReleaseMismatchError):
            env.select_template([old])

        with pytest.raises(TemplateReleaseMismatchError):
            env.get_or_select_template(old)

        # select_template reports the foreign object instead of silently
        # skipping it or loading another candidate.
        with pytest.raises(TemplateReleaseMismatchError):
            env.select_template([old, "a"])

    def test_unaffiliated_template_is_rejected(self):
        env = self.make_env()
        env.publish("v1", {"a": digest("A")})

        for template in (env.from_string("x"), Template("x")):
            with pytest.raises(TemplateReleaseMismatchError):
                env.get_template(template)

    def test_previous_release_environment_still_accepts_its_objects(self):
        env = self.make_env()
        v1 = env.publish("v1", {"a": digest("A")})
        old = v1.environment.get_template("a")
        env.publish("v2", {"a": digest("A")})

        # The old release view keeps working and keeps accepting its own
        # objects, independently of the active release.
        assert v1.environment.get_template(old) is old
        assert old.render() == "A"


class TestCaches:
    def test_template_object_cache_is_used(self):
        env = Environment(
            loader=DictLoader({"a": "A"}),
            releases_enabled=True,
        )
        release = env.publish("v1", {"a": digest("A")})

        first = env.get_template("a")
        assert env.get_template("a") is first
        # The release environment shares the environment's cache.
        assert release.environment.get_template("a") is first
        assert first._release is release

    def test_template_object_cache_size_zero(self):
        env = Environment(
            loader=DictLoader({"a": "A"}),
            releases_enabled=True,
            cache_size=0,
        )
        env.publish("v1", {"a": digest("A")})

        assert env.get_template("a") is not env.get_template("a")

    def test_bytecode_cache_is_read_and_written(self):
        backend = RecordingBytecodeCache()
        env = Environment(
            loader=DictLoader({"a": "A"}),
            releases_enabled=True,
            bytecode_cache=backend,
        )
        env.publish("v1", {"a": digest("A")})

        # Publishing populates the cache.
        assert len(backend.writes) == 1
        key = backend.writes[0]
        assert key in backend.store

        env.get_template("a").render()
        assert backend.reads[-1] == key

    def test_bytecode_cache_is_scoped_per_release(self):
        mapping = {"a": "A"}
        backend = RecordingBytecodeCache()
        env = Environment(
            loader=DictLoader(mapping),
            releases_enabled=True,
            bytecode_cache=backend,
        )
        env.publish("v1", manifest(mapping))
        v1_key = backend.writes[-1]

        mapping["a"] = "B"
        env.publish("v2", manifest(mapping))
        v2_key = backend.writes[-1]

        assert v1_key != v2_key
        assert env.get_template("a").render() == "B"

    def test_bytecode_cache_is_scoped_per_environment(self):
        mapping = {"a": "A"}
        backend = RecordingBytecodeCache()
        env1 = Environment(
            loader=DictLoader(mapping),
            releases_enabled=True,
            bytecode_cache=backend,
        )
        env2 = Environment(
            loader=DictLoader(mapping),
            releases_enabled=True,
            bytecode_cache=backend,
        )

        env1.publish("v1", manifest(mapping))
        assert len(backend.writes) == 1

        env2.publish("v1", manifest(mapping))
        # The second environment did not reuse the first one's entry, it
        # read its own scoped key, missed, and wrote a new entry.
        assert len(backend.writes) == 2
        assert backend.writes[0] != backend.writes[1]
        assert env2.get_template("a").render() == "A"

    def test_stale_bytecode_entry_is_ignored(self):
        backend = RecordingBytecodeCache()
        env = Environment(
            loader=DictLoader({"a": "A"}),
            releases_enabled=True,
            bytecode_cache=backend,
        )
        env.publish("v1", {"a": digest("A")})
        key = backend.writes[0]

        # Replace the entry with bytes that cannot describe this source.
        backend.store[key] = b"not bytecode"
        env.cache = None

        assert env.get_template("a").render() == "A"
        assert key in backend.writes[-1:]

    def test_release_survives_with_filesystem_loader(self, filesystem_loader, tmp_path):
        from jinja2 import FileSystemBytecodeCache

        here = tmp_path / "templates"
        here.mkdir()
        (here / "page.html").write_text("page|{% include 'part.html' %}")
        (here / "part.html").write_text("part-v1")

        from jinja2 import FileSystemLoader

        loader = FileSystemLoader(str(here))
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir()

        def build():
            return Environment(
                loader=loader,
                releases_enabled=True,
                bytecode_cache=FileSystemBytecodeCache(str(cache_dir)),
            )

        def release_manifest():
            return {
                name: hashlib.sha256((here / name).read_bytes()).hexdigest()
                for name in ("page.html", "part.html")
            }

        env1 = build()
        env1.publish("v1", release_manifest())
        stream = env1.get_template("page.html").generate()
        assert next(stream) == "page|"

        (here / "part.html").write_text("part-v2")
        env1.publish("v2", release_manifest())
        assert list(stream) == ["part-v1"]
        assert env1.get_template("page.html").render() == "page|part-v2"

        # A second environment sharing the cache backend gets its own
        # entries, then keeps rendering after the files are gone.
        env2 = build()
        env2.publish("v1", release_manifest())
        (here / "page.html").unlink()
        (here / "part.html").unlink()

        assert env1.get_template("page.html").render() == "page|part-v2"
        assert env2.get_template("page.html").render() == "page|part-v2"
        # env1 wrote two releases (2 templates each), env2 wrote one.  No
        # environment reused another's entry.
        assert len(list(cache_dir.iterdir())) == 6


class TestStreaming:
    def test_sync_stream_keeps_its_release(self):
        mapping = {"a": "start|{% include 'p' %}", "p": "P1"}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))
        stream = env.get_template("a").generate()

        assert next(stream) == "start|"

        mapping["p"] = "P2"
        env.publish("v2", manifest(mapping))

        assert list(stream) == ["P1"]
        assert env.get_template("a").render() == "start|P2"

    def test_template_stream_keeps_its_release(self):
        mapping = {"a": "{{ 'x' }}|{% include 'p' %}", "p": "P1"}
        env = Environment(loader=DictLoader(mapping), releases_enabled=True)
        env.publish("v1", manifest(mapping))
        stream = env.get_template("a").stream()
        stream.enable_buffering(2)

        first = next(stream)
        mapping["p"] = "P2"
        env.publish("v2", manifest(mapping))

        assert first + "".join(stream) == "x|P1"

    def test_async_stream_keeps_its_release(self, run_async_fn):
        async def main():
            mapping = {"a": "start|{% include 'p' %}", "p": "P1"}
            env = Environment(
                loader=DictLoader(mapping),
                releases_enabled=True,
                enable_async=True,
            )
            env.publish("v1", manifest(mapping))
            stream = env.get_template("a").generate_async()

            first = await stream.__anext__()
            assert first == "start|"

            mapping["p"] = "P2"
            env.publish("v2", manifest(mapping))

            rest = [chunk async for chunk in stream]
            assert rest == ["P1"]
            assert await env.get_template("a").render_async() == "start|P2"

        run_async_fn(main)


class TestConcurrency:
    def test_publishes_and_lookups_are_serializable(self):
        # Each version maps to a distinct, internally consistent snapshot.
        # The loader picks the snapshot from a thread-local set by the
        # publishing thread, so concurrent publishers never read each
        # other's state.
        snapshots = {
            f"v{i}": {"a": f"V{i}|{{% include 'p' %}}", "p": f"P{i}"}
            for i in range(1, 11)
        }
        local = threading.local()

        class VersionedLoader(DictLoader):
            def get_source(self, environment, template):
                version = getattr(local, "version", None)
                snapshot = snapshots[version]

                if template not in snapshot:
                    raise TemplateNotFound(template)

                return snapshot[template], None, None

        env = Environment(
            loader=VersionedLoader({}),
            releases_enabled=True,
            cache_size=-1,
        )
        local.version = "v1"
        env.publish("v1", manifest(snapshots["v1"]))
        local.version = None
        expected = {f"V{version[1:]}|P{version[1:]}" for version in snapshots}
        errors = []
        stop = threading.Event()

        def reader():
            try:
                while not stop.is_set():
                    rendered = env.get_template("a").render()

                    if rendered not in expected:
                        errors.append(rendered)
            except Exception as e:  # pragma: no cover - failure reporting
                errors.append(e)

        def publisher(version):
            try:
                local.version = version
                env.publish(version, manifest(snapshots[version]))
            except Exception as e:  # pragma: no cover - failure reporting
                errors.append(e)
            finally:
                local.version = None

        readers = [threading.Thread(target=reader) for _ in range(4)]
        publishers = [
            threading.Thread(target=publisher, args=(f"v{i}",)) for i in range(2, 11)
        ]

        for thread in readers + publishers:
            thread.start()

        try:
            for thread in publishers:
                thread.join()
        finally:
            stop.set()
            for thread in readers:
                thread.join()

        assert errors == []
        # Every successful publish happened exactly once, in some order.
        assert env.used_release_versions == frozenset(f"v{i}" for i in range(1, 11))
        assert env.get_template("a").render() in expected
