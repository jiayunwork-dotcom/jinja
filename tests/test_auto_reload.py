"""Regression tests for auto reloading of context-free imports and
includes, and the template modules they initialize.
"""

import asyncio
import os

import pytest

from jinja2 import Environment
from jinja2.exceptions import TemplateNotFound
from jinja2.loaders import ChoiceLoader
from jinja2.loaders import DictLoader
from jinja2.loaders import FileSystemLoader
from jinja2.sandbox import SandboxedEnvironment


def _write(path, content, keep_mtime=None):
    with open(path, "w") as f:
        f.write(content)

    if keep_mtime is not None:
        os.utime(path, (keep_mtime, keep_mtime))


def _rewrite(path, content):
    """Rewrite a file preserving its modification time."""
    mtime = os.stat(path).st_mtime
    _write(path, content, keep_mtime=mtime)


@pytest.fixture()
def template_dir(tmp_path):
    return tmp_path


@pytest.fixture()
def fs_env(template_dir):
    return Environment(loader=FileSystemLoader(template_dir))


class TestTemplateAutoReload:
    def test_get_template_prefers_new_override(self, template_dir, fs_env):
        fallback = template_dir / "fallback"
        override = template_dir / "override"
        fallback.mkdir()
        override.mkdir()
        _write(fallback / "t.html", "fallback")
        fs_env.loader = FileSystemLoader([override, fallback])

        assert fs_env.get_template("t.html").render() == "fallback"

        _write(override / "t.html", "override")
        assert fs_env.get_template("t.html").render() == "override"

    def test_get_template_same_mtime_content_change(self, template_dir, fs_env):
        target = template_dir / "t.html"
        _write(target, "one")
        assert fs_env.get_template("t.html").render() == "one"

        _rewrite(target, "two")
        assert fs_env.get_template("t.html").render() == "two"

    def test_template_not_found_still_raised(self, fs_env):
        with pytest.raises(TemplateNotFound):
            fs_env.get_template("missing.html")

    def test_select_template_and_ignore_missing(self, template_dir, fs_env):
        _write(template_dir / "a.html", "A")
        assert fs_env.select_template(["missing.html", "a.html"]).render() == "A"

        page = fs_env.from_string(
            '{% include ["m1", "m2"] ignore missing %}done'
        )
        assert page.render() == "done"

    def test_choice_loader_reselection(self, template_dir, fs_env):
        first = template_dir / "first"
        second = template_dir / "second"
        first.mkdir()
        second.mkdir()
        _write(second / "t.html", "second")
        fs_env.loader = ChoiceLoader(
            [FileSystemLoader(first), FileSystemLoader(second)]
        )

        assert fs_env.get_template("t.html").render() == "second"
        _write(first / "t.html", "first")
        assert fs_env.get_template("t.html").render() == "first"
        os.remove(first / "t.html")
        assert fs_env.get_template("t.html").render() == "second"


class TestModuleReload:
    def test_context_free_import_tracks_dependency(self, template_dir, fs_env):
        _write(
            template_dir / "macros.html",
            "{% macro m() %}OLD{% endmacro %}",
        )
        _write(
            template_dir / "page.html",
            '{% import "macros.html" as x %}{{ x.m() }}',
        )
        page = fs_env.get_template("page.html")
        assert page.render() == "OLD"

        _rewrite(
            template_dir / "macros.html",
            "{% macro m() %}NEW{% endmacro %}",
        )
        assert page.render() == "NEW"
        # The rebuilt module is reused afterwards.
        assert page.render() == "NEW"

    def test_from_import_without_context(self, template_dir, fs_env):
        _write(template_dir / "values.html", "{% set v = 1 %}")
        _write(
            template_dir / "page.html",
            '{% from "values.html" import v %}{{ v }}',
        )
        page = fs_env.get_template("page.html")
        assert page.render() == "1"

        _rewrite(template_dir / "values.html", "{% set v = 2 %}")
        assert page.render() == "2"

    def test_include_without_context(self, template_dir, fs_env):
        _write(template_dir / "inc.html", "INC-OLD")
        _write(
            template_dir / "page.html",
            '{% include "inc.html" without context %}',
        )
        page = fs_env.get_template("page.html")
        assert page.render() == "INC-OLD"

        _rewrite(template_dir / "inc.html", "INC-NEW")
        assert page.render() == "INC-NEW"

    def test_missing_candidate_later_selected(self, template_dir, fs_env):
        _write(template_dir / "inc.html", "INC")
        _write(
            template_dir / "page.html",
            '{% include ["opt.html", "inc.html"] without context %}',
        )
        page = fs_env.get_template("page.html")
        assert page.render() == "INC"

        _write(template_dir / "opt.html", "OPT")
        assert page.render() == "OPT"

    def test_unselected_file_change_keeps_module(self, template_dir):
        """Changing a file that lost the lookup to a higher priority
        file must not reinitialize a module that reused the winner.
        """
        primary = template_dir / "primary"
        fallback = template_dir / "fallback"
        primary.mkdir()
        fallback.mkdir()
        _write(primary / "inc.html", "PRIMARY")
        _write(fallback / "inc.html", "FALLBACK")
        _write(
            primary / "page.html",
            '{% include "inc.html" without context %}',
        )

        fetched = []

        class CountingLoader(FileSystemLoader):
            def get_source(self, environment, template):
                fetched.append(template)
                return super().get_source(environment, template)

        env = Environment(loader=CountingLoader([primary, fallback]))
        page = env.get_template("page.html")
        assert page.render() == "PRIMARY"

        fetched.clear()
        # The fallback file changes; it remains unselected so the
        # cached module is reused and its source is never fetched.
        _rewrite(fallback / "inc.html", "FALLBACK2")
        assert page.render() == "PRIMARY"
        assert "inc.html" not in fetched

    def test_untaken_branch_file_ignored(self, template_dir, fs_env):
        _write(
            template_dir / "branch.html",
            '{% if false %}{% include "never.html" %}{% endif %}DONE',
        )
        page = fs_env.get_template("branch.html")
        assert page.render() == "DONE"

        _write(template_dir / "never.html", "NEVER")
        assert page.render() == "DONE"
        os.remove(template_dir / "never.html")
        assert page.render() == "DONE"

    def test_initialization_runs_once_when_unchanged(self, template_dir):
        calls = []

        class CountingLoader(FileSystemLoader):
            def get_source(self, environment, template):
                calls.append(template)
                return super().get_source(environment, template)

        _write(template_dir / "m.html", "{% macro x() %}X{% endmacro %}")
        _write(
            template_dir / "p.html",
            '{% import "m.html" as mod %}{{ mod.x() }}',
        )
        env = Environment(loader=CountingLoader(template_dir))
        page = env.get_template("p.html")
        assert page.render() == "X"
        assert page.render() == "X"

        # m.html's source is only fetched once: the module is reused.
        assert calls.count("m.html") == 1

    def test_initialization_reruns_after_same_mtime_change(self, template_dir):
        calls = []

        class CountingLoader(FileSystemLoader):
            def get_source(self, environment, template):
                calls.append(template)
                return super().get_source(environment, template)

        _write(template_dir / "m.html", "{% set v = 1 %}")
        _write(
            template_dir / "p.html",
            '{% from "m.html" import v %}{{ v }}',
        )
        env = Environment(loader=CountingLoader(template_dir))
        page = env.get_template("p.html")
        assert page.render() == "1"

        _rewrite(template_dir / "m.html", "{% set v = 2 %}")
        assert page.render() == "2"
        # The changed module source was fetched again to reinitialize.
        assert calls.count("m.html") == 2
        # Further renders reuse the rebuilt module.
        assert page.render() == "2"
        assert calls.count("m.html") == 2

    def test_auto_reload_disabled_keeps_old_module(self, template_dir):
        _write(template_dir / "m.html", "{% macro x() %}OLD{% endmacro %}")
        _write(
            template_dir / "p.html",
            '{% import "m.html" as mod %}{{ mod.x() }}',
        )
        env = Environment(
            loader=FileSystemLoader(template_dir), auto_reload=False
        )
        page = env.get_template("p.html")
        assert page.render() == "OLD"

        _rewrite(template_dir / "m.html", "{% macro x() %}NEW{% endmacro %}")
        assert page.render() == "OLD"

    def test_mixed_choice_loader_dict_then_filesystem(self, template_dir):
        """A ChoiceLoader that initially resolves through a loader
        without origin support keeps reloading, and switches correctly
        once a filesystem based loader takes over the name.
        """
        mapping = {
            "m.html": "{% macro x() %}DICT-OLD{% endmacro %}",
            "p.html": '{% import "m.html" as mod %}{{ mod.x() }}',
        }
        env = Environment(
            loader=ChoiceLoader(
                [FileSystemLoader(template_dir), DictLoader(mapping)]
            )
        )
        page = env.get_template("p.html")
        assert page.render() == "DICT-OLD"

        mapping["m.html"] = "{% macro x() %}DICT-NEW{% endmacro %}"
        assert page.render() == "DICT-NEW"

        _write(template_dir / "m.html", "{% macro x() %}FS{% endmacro %}")
        assert page.render() == "FS"


class TestSandboxModuleReload:
    def test_sandboxed_environment_reloads(self, template_dir):
        _write(template_dir / "m.html", "{% macro x() %}OLD{% endmacro %}")
        _write(
            template_dir / "p.html",
            '{% import "m.html" as mod %}{{ mod.x() }}',
        )
        env = SandboxedEnvironment(loader=FileSystemLoader(template_dir))
        page = env.get_template("p.html")
        assert page.render() == "OLD"

        _rewrite(template_dir / "m.html", "{% macro x() %}NEW{% endmacro %}")
        assert page.render() == "NEW"


class TestAsyncModuleReload:
    @staticmethod
    def _run(coro):
        return asyncio.run(coro)

    def test_async_import_tracks_dependency(self, template_dir):
        _write(template_dir / "m.html", "{% macro x() %}OLD{% endmacro %}")
        _write(
            template_dir / "p.html",
            '{% import "m.html" as mod %}{{ mod.x() }}',
        )
        env = Environment(
            loader=FileSystemLoader(template_dir), enable_async=True
        )
        page = env.get_template("p.html")

        assert self._run(page.render_async()) == "OLD"
        _rewrite(template_dir / "m.html", "{% macro x() %}NEW{% endmacro %}")
        assert self._run(page.render_async()) == "NEW"
        assert self._run(page.render_async()) == "NEW"

    def test_async_include_without_context(self, template_dir):
        _write(template_dir / "inc.html", "INC-OLD")
        _write(
            template_dir / "p.html",
            '{% include "inc.html" without context %}',
        )
        env = Environment(
            loader=FileSystemLoader(template_dir), enable_async=True
        )
        page = env.get_template("p.html")

        assert self._run(page.render_async()) == "INC-OLD"
        _rewrite(template_dir / "inc.html", "INC-NEW")
        assert self._run(page.render_async()) == "INC-NEW"

    def test_async_missing_candidate_later_selected(self, template_dir):
        _write(template_dir / "inc.html", "INC")
        _write(
            template_dir / "p.html",
            '{% include ["opt.html", "inc.html"] without context %}',
        )
        env = Environment(
            loader=FileSystemLoader(template_dir), enable_async=True
        )
        page = env.get_template("p.html")

        assert self._run(page.render_async()) == "INC"
        _write(template_dir / "opt.html", "OPT")
        assert self._run(page.render_async()) == "OPT"


class TestSuspendedInitialization:
    def test_suspended_init_discarded_after_reload(self, template_dir):
        """A module initialization that suspends inside a global
        function must not leave a stale module behind once another render
        reloads its dependency.
        """
        _write(template_dir / "dep.html", "DEP-OLD")
        _write(
            template_dir / "mod.html",
            "{{ gate() }}{% set value = 'MOD-' ~ dep() %}",
        )
        _write(
            template_dir / "page.html",
            '{% import "mod.html" as m %}[{{ m.value }}]',
        )

        class Pause(Exception):
            pass

        state = {"allow": False}

        def gate():
            if not state["allow"]:
                raise Pause()
            return ""

        def dep():
            return env.get_template("dep.html").render()

        env = Environment(loader=FileSystemLoader(template_dir))
        env.globals["gate"] = gate
        env.globals["dep"] = dep

        page = env.get_template("page.html")
        mod = env.get_template("mod.html")

        with pytest.raises(Pause):
            page.render()
        assert mod._module is None

        _rewrite(template_dir / "dep.html", "DEP-NEW")
        state["allow"] = True

        assert page.render() == "[MOD-DEP-NEW]"
        generation = env._module_generation
        assert mod._module is not None
        assert mod._module._generation == generation

        # A module built from the old state is considered stale.
        stale = mod.make_module()
        stale._generation = generation - 1
        assert not mod._is_default_module_current(stale)
        assert page.render() == "[MOD-DEP-NEW]"

    def test_async_suspended_init_does_not_poison_cache(self, template_dir):
        _write(template_dir / "dep.html", "DEP-OLD")
        _write(
            template_dir / "mod.html",
            "{{ gate() }}{% set value = 'MOD-' ~ dep() %}",
        )
        _write(
            template_dir / "page.html",
            '{% import "mod.html" as m %}[{{ m.value }}]',
        )

        async def scenario():
            release_old = asyncio.Event()
            release_new = asyncio.Event()
            release_new.set()

            async def gate():
                await release_old.wait()
                return ""

            async def gate_open():
                await release_new.wait()
                return ""

            async def dep():
                return await env.get_template("dep.html").render_async()

            env = Environment(
                loader=FileSystemLoader(template_dir), enable_async=True
            )
            env.globals["gate"] = gate
            env.globals["dep"] = dep
            page = env.get_template("page.html")
            mod = env.get_template("mod.html")

            task = asyncio.ensure_future(page.render_async())
            await asyncio.sleep(0.05)
            assert not task.done()

            env.globals["gate"] = gate_open
            _rewrite(template_dir / "dep.html", "DEP-NEW")

            assert await page.render_async() == "[MOD-DEP-NEW]"
            generation = env._module_generation
            assert mod._module._generation == generation

            release_old.set()
            await task

            assert mod._module._generation == generation
            assert await page.render_async() == "[MOD-DEP-NEW]"

        asyncio.run(scenario())
