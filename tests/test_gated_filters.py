import asyncio

import pytest

from jinja2 import DictLoader
from jinja2.bccache import FileSystemBytecodeCache
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment


@pytest.fixture
def env():
    env = SandboxedEnvironment(gated_filters=("secret",))
    env.filters["secret"] = lambda value: f"secret({value})"
    return env


class TestGatedFilterConfig:
    @pytest.mark.parametrize(
        "gated",
        [
            ["secret"],
            ("secret", "secret"),
            ("",),
            (42,),
            (None,),
        ],
    )
    def test_invalid_gated_filters(self, gated):
        with pytest.raises(ValueError):
            SandboxedEnvironment(gated_filters=gated)

    def test_empty_tuple_is_default(self):
        env = SandboxedEnvironment()
        assert env.gated_filters == ()

    def test_valid_gated_filters(self):
        env = SandboxedEnvironment(gated_filters=("a", "b"))
        assert env.gated_filters == ("a", "b")

    def test_subclass_class_attribute(self):
        class MyEnv(SandboxedEnvironment):
            gated_filters = ("secret",)

        assert MyEnv().gated_filters == ("secret",)
        assert MyEnv(gated_filters=()).gated_filters == ()


class TestFilterAccessValidation:
    def test_names_must_be_tuple(self, env):
        template = env.from_string("{{ x }}")

        with pytest.raises(ValueError):
            template.with_filter_access(["secret"])

    @pytest.mark.parametrize("names", [("secret", "secret"), ("",), (1,)])
    def test_names_format(self, env, names):
        template = env.from_string("{{ x }}")

        with pytest.raises(ValueError):
            template.with_filter_access(names)

    def test_name_must_be_gated(self, env):
        template = env.from_string("{{ x }}")

        with pytest.raises(ValueError):
            template.with_filter_access(("upper",))

        with pytest.raises(ValueError):
            template.with_filter_access(("secret", "upper"))

    def test_empty_names_allowed(self, env):
        template = env.from_string("{{ x }}")
        render = template.with_filter_access(())
        assert render.render(x=1) == "1"

    def test_valid_names(self, env):
        template = env.from_string("{{ x|secret }}")
        render = template.with_filter_access(("secret",))
        assert render.render(x=1) == "secret(1)"


class TestGatedFilterRendering:
    def test_direct_render_not_authorized(self, env):
        template = env.from_string("{{ x|secret }}")

        with pytest.raises(SecurityError):
            template.render(x=1)

    def test_authorized_render(self, env):
        template = env.from_string("{{ x|secret }}")
        render = template.with_filter_access(("secret",))
        assert render.render(x=1) == "secret(1)"

    def test_other_filters_still_work(self, env):
        template = env.from_string("{{ x|upper }}-{{ y|secret }}")
        # upper is usable without authorization; secret is not
        with pytest.raises(SecurityError):
            template.render(x="a", y="b")
        render = template.with_filter_access(("secret",))
        assert render.render(x="a", y="b") == "A-secret(b)"

    def test_filter_called_once(self, env):
        calls = []

        def counting(value):
            calls.append(value)
            return value

        env.filters["secret"] = counting
        template = env.from_string("{{ x|secret }}")
        render = template.with_filter_access(("secret",))
        render.render(x=1)
        render.render(x=2)
        assert calls == [1, 2]

    def test_unvisited_branch_no_error(self, env):
        template = env.from_string(
            "{% if false %}{{ x|secret }}{% else %}ok{% endif %}"
        )
        assert template.render(x=1) == "ok"

    def test_visited_branch_denied(self, env):
        template = env.from_string("{% if true %}{{ x|secret }}{% endif %}")
        with pytest.raises(SecurityError):
            template.render(x=1)

    def test_conditional_expression(self, env):
        template = env.from_string("{{ (x|secret) if flag else 'none' }}")
        assert template.render(flag=False) == "none"
        with pytest.raises(SecurityError):
            template.render(flag=True, x=1)
        render = template.with_filter_access(("secret",))
        assert render.render(flag=True, x=1) == "secret(1)"

    def test_filter_block(self, env):
        template = env.from_string("{% filter secret %}hi{% endfilter %}")
        with pytest.raises(SecurityError):
            template.render()
        render = template.with_filter_access(("secret",))
        assert render.render() == "secret(hi)"

    def test_map_by_name_denied(self, env):
        template = env.from_string('{{ [1, 2]|map("secret")|list }}')
        with pytest.raises(SecurityError):
            template.render()

    def test_map_by_name_authorized(self, env):
        template = env.from_string('{{ [1, 2]|map("secret")|list }}')
        render = template.with_filter_access(("secret",))
        assert render.render() == "['secret(1)', 'secret(2)']"

    def test_map_attribute_unaffected(self, env):
        template = env.from_string('{{ users|map(attribute="name")|list }}')
        assert template.render(users=[{"name": "a"}, {"name": "b"}]) == "['a', 'b']"

    def test_compile_does_not_run_filter(self, env):
        calls = []
        env.filters["secret"] = lambda value: calls.append(value)
        env.from_string("{{ (1 + 2)|secret }}")
        assert calls == []

    def test_independent_render_objects(self, env):
        template = env.from_string("{{ x|secret }}")
        denied = template.with_filter_access(())
        allowed = template.with_filter_access(("secret",))

        with pytest.raises(SecurityError):
            denied.render(x=1)
        assert allowed.render(x=2) == "secret(2)"
        with pytest.raises(SecurityError):
            denied.render(x=3)


class TestGatedFilterStreaming:
    def test_generate_denied(self, env):
        template = env.from_string("lead{{ x|secret }}tail")
        with pytest.raises(SecurityError):
            list(template.generate(x=1))

    def test_generate_authorized(self, env):
        template = env.from_string("lead{{ x|secret }}tail")
        render = template.with_filter_access(("secret",))
        assert "".join(render.generate(x=1)) == "leadsecret(1)tail"

    def test_delivered_pieces_kept(self, env):
        template = env.from_string("lead{% for i in items %}{{ i|secret }}{% endfor %}")
        stream = template.generate(items=[1])
        assert next(stream) == "lead"
        with pytest.raises(SecurityError):
            next(stream)

    def test_interleaved_streams(self, env):
        template = env.from_string("{% for i in items %}{{ i|secret }}{% endfor %}")
        denied = template.with_filter_access(()).generate(items=[1])
        allowed = template.with_filter_access(("secret",)).generate(items=[9])
        assert "".join(allowed) == "secret(9)"
        with pytest.raises(SecurityError):
            next(denied)


class TestGatedFilterImports:
    def _env(self):
        loader = DictLoader(
            {
                "macros.html": (
                    "{% macro m(value) %}M[{{ value|secret }}]{% endmacro %}"
                ),
                "include.html": "I[{{ value|secret }}]",
                "base.html": "B{% block body %}{{ value|secret }}{% endblock %}",
                "child.html": (
                    '{% extends "base.html" %}'
                    "{% block body %}C{{ value|secret }}{% endblock %}"
                ),
            }
        )
        env = SandboxedEnvironment(loader=loader, gated_filters=("secret",))
        env.filters["secret"] = lambda value: f"secret({value})"
        return env

    def test_include_with_context(self):
        env = self._env()
        template = env.from_string('{% include "include.html" %}')
        with pytest.raises(SecurityError):
            template.render(value=1)
        render = template.with_filter_access(("secret",))
        assert render.render(value=1) == "I[secret(1)]"

    def test_include_without_context(self):
        env = self._env()
        env.globals["value"] = 7
        template = env.from_string('{% include "include.html" without context %}')
        with pytest.raises(SecurityError):
            list(template.generate())
        render = template.with_filter_access(("secret",))
        assert render.render() == "I[secret(7)]"

    def test_import_with_context(self):
        env = self._env()
        template = env.from_string('{% import "macros.html" as lib %}{{ lib.m(1) }}')
        with pytest.raises(SecurityError):
            template.render()
        render = template.with_filter_access(("secret",))
        assert render.render() == "M[secret(1)]"

    def test_from_import_without_context(self):
        env = self._env()
        template = env.from_string('{% from "macros.html" import m %}{{ m(1) }}')
        with pytest.raises(SecurityError):
            template.render()
        render = template.with_filter_access(("secret",))
        assert render.render() == "M[secret(1)]"

    def test_module_cache_not_shared_between_access_sets(self):
        env = self._env()
        template = env.from_string('{% from "macros.html" import m %}{{ m(1) }}')
        allowed = template.with_filter_access(("secret",))
        assert allowed.render() == "M[secret(1)]"
        # The module rendered above must not be reused by an unauthorized
        # render.
        with pytest.raises(SecurityError):
            template.render()
        assert allowed.render() == "M[secret(1)]"

    def test_inheritance(self):
        env = self._env()
        child = env.get_template("child.html")
        with pytest.raises(SecurityError):
            child.render(value=1)
        render = child.with_filter_access(("secret",))
        assert render.render(value=1) == "BCsecret(1)"


class TestGatedFilterBytecodeCache:
    def test_cache_key_includes_gated_names(self, tmp_path):
        cache = FileSystemBytecodeCache(str(tmp_path))
        source = "{{ x|secret }}"

        class CountingEnv(SandboxedEnvironment):
            compiles = 0

            def compile(self, *args, **kwargs):
                type(self).compiles += 1
                return super().compile(*args, **kwargs)

        def make_env(gated):
            env = CountingEnv(
                loader=DictLoader({"t.html": source}),
                gated_filters=gated,
                bytecode_cache=cache,
            )
            env.filters["secret"] = lambda value: value
            return env

        make_env(("secret",)).get_template("t.html")
        assert CountingEnv.compiles == 1
        # identical configuration and names reuses the cache entry
        make_env(("secret",)).get_template("t.html")
        assert CountingEnv.compiles == 1
        # different gated names invalidate the cached bytecode
        make_env(("other",)).get_template("t.html")
        assert CountingEnv.compiles == 2
        # no gated filters is again a different entry
        make_env(()).get_template("t.html")
        assert CountingEnv.compiles == 3


class TestGatedFilterAsync:
    def test_async_render(self, env):
        async def secret(value):
            await asyncio.sleep(0)
            return f"secret({value})"

        async_env = SandboxedEnvironment(gated_filters=("secret",), enable_async=True)
        async_env.filters["secret"] = secret
        template = async_env.from_string("{{ x|secret }}")

        with pytest.raises(SecurityError):
            asyncio.run(template.render_async(x=1))

        render = template.with_filter_access(("secret",))
        assert asyncio.run(render.render_async(x=1)) == "secret(1)"

    def test_async_generate(self, env):
        async_env = SandboxedEnvironment(gated_filters=("secret",), enable_async=True)
        async_env.filters["secret"] = lambda value: f"secret({value})"
        template = async_env.from_string("lead{{ x|secret }}")

        async def run():
            stream = template.with_filter_access(("secret",)).generate_async(x=1)
            pieces = [piece async for piece in stream]
            return "".join(pieces)

        assert asyncio.run(run()) == "leadsecret(1)"

    def test_async_map(self, env):
        async_env = SandboxedEnvironment(gated_filters=("secret",), enable_async=True)
        async_env.filters["secret"] = lambda value: f"secret({value})"
        template = async_env.from_string('{{ [1]|map("secret")|list }}')

        with pytest.raises(SecurityError):
            asyncio.run(template.render_async())

        render = template.with_filter_access(("secret",))
        assert asyncio.run(render.render_async()) == "['secret(1)']"
