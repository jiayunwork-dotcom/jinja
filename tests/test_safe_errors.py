import asyncio
import inspect
import pickle
import traceback

import pytest

from jinja2 import ChoiceLoader
from jinja2 import DictLoader
from jinja2 import Environment
from jinja2 import ModuleLoader
from jinja2 import PrefixLoader
from jinja2 import SafeTemplateError
from jinja2 import StrictUndefined
from jinja2 import TemplateNotFound
from jinja2 import TemplateSyntaxError
from jinja2 import UndefinedError
from jinja2.nativetypes import NativeEnvironment

TEMPLATES = {
    "outer": "outer before\n{% include 'inner' %}\nafter\n",
    "inner": "inner one\n{{ missing }}\ninner three\n",
    "bad": "bad one\n{% if %}\nbad three\n",
    "outer_bad": "outer one\n{% include 'bad' %}\nouter three\n",
    "macros": (
        "{% macro render(item) %}"
        "macro one\n{{ item.value }}\nmacro three"
        "{% endmacro %}{{ render(missing) }}\n"
    ),
    "parent": (
        "parent one\n{% block content %}parent block{% endblock %}\nparent three\n"
    ),
    "child": (
        "{% extends 'parent' %}\n{% block content %}\n{{ missing }}\n{% endblock %}\n"
    ),
    "filter": "filter one\n{{ value|explode }}\nfilter three\n",
    "missing_include": "one\n{% include 'missing' %}\nthree\n",
    "ignore_missing": "one\n{% include 'missing' ignore missing %}\nthree\n",
}

NAMES = {
    "outer": "OUTER",
    "inner": "INNER",
    "bad": "BAD",
    "outer_bad": "OUTER_BAD",
    "macros": "MACROS",
    "parent": "PARENT",
    "child": "CHILD",
    "filter": "FILTER",
    "missing_include": "MISSING_INCLUDE",
    "ignore_missing": "IGNORE_MISSING",
}


class SensitiveError(Exception):
    def __init__(self):
        super().__init__("secret message")
        self.secret_attribute = "secret attribute"


@pytest.fixture
def safe_env():
    env = Environment(
        loader=DictLoader(TEMPLATES),
        undefined=StrictUndefined,
        enable_async=True,
        safe_error_reporting=True,
        safe_template_names=NAMES,
    )
    env.filters["explode"] = lambda value: (_ for _ in ()).throw(SensitiveError())
    return env


def test_safe_mode_is_opt_in():
    env = Environment(loader=DictLoader(TEMPLATES), undefined=StrictUndefined)

    with pytest.raises(TemplateNotFound):
        env.get_template("missing")

    with pytest.raises(TemplateSyntaxError):
        env.from_string("a\n{% if %}")

    with pytest.raises(UndefinedError):
        env.from_string("a\n{{ missing }}").render()


def test_safe_error_types_and_anonymous_name(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("missing")

    assert isinstance(exc_info.value, SafeTemplateError)
    assert exc_info.value.error_type == SafeTemplateError.NOT_FOUND
    assert exc_info.value.positions == []
    assert exc_info.value.args == ("A template was not found.",)

    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("bad")

    assert isinstance(exc_info.value, SafeTemplateError)
    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("BAD", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.from_string("a\n{% if %}")

    assert isinstance(exc_info.value, SafeTemplateError)
    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("<anonymous template>", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("inner").render()

    assert isinstance(exc_info.value, SafeTemplateError)
    assert exc_info.value.error_type == SafeTemplateError.UNDEFINED
    assert exc_info.value.positions == [("INNER", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("filter").render(value=object())

    assert isinstance(exc_info.value, SafeTemplateError)
    assert exc_info.value.error_type == SafeTemplateError.OTHER
    assert exc_info.value.positions == [("FILTER", 2)]


def test_all_public_entry_points_raise_safe_template_error(safe_env):
    async def check_async():
        with pytest.raises(SafeTemplateError) as async_render_error:
            await safe_env.get_template("inner").render_async()

        assert isinstance(async_render_error.value, SafeTemplateError)

        with pytest.raises(SafeTemplateError) as async_generate_error:
            async for _ in safe_env.get_template("inner").generate_async():
                pass

        assert isinstance(async_generate_error.value, SafeTemplateError)

    with pytest.raises(SafeTemplateError) as get_error:
        safe_env.get_template("missing")

    with pytest.raises(SafeTemplateError) as from_string_error:
        safe_env.from_string("a\n{% if %}")

    with pytest.raises(SafeTemplateError) as render_error:
        safe_env.get_template("inner").render()

    with pytest.raises(SafeTemplateError) as generate_error:
        list(safe_env.get_template("inner").generate())

    assert isinstance(get_error.value, SafeTemplateError)
    assert isinstance(from_string_error.value, SafeTemplateError)
    assert isinstance(render_error.value, SafeTemplateError)
    assert isinstance(generate_error.value, SafeTemplateError)
    asyncio.run(check_async())


def test_native_environment_uses_safe_render_errors():
    env = NativeEnvironment(
        undefined=StrictUndefined,
        safe_error_reporting=True,
    )
    template = env.from_string("a\n{{ missing + 1 }}")

    with pytest.raises(SafeTemplateError) as exc_info:
        template.render()

    assert exc_info.value.error_type == SafeTemplateError.UNDEFINED
    assert exc_info.value.positions == [("<anonymous template>", 2)]


def test_native_async_environment_uses_safe_render_errors():
    env = NativeEnvironment(
        undefined=StrictUndefined,
        enable_async=True,
        safe_error_reporting=True,
    )
    template = env.from_string("a\n{{ missing + 1 }}")

    with pytest.raises(SafeTemplateError) as exc_info:
        asyncio.run(template.render_async())

    assert exc_info.value.error_type == SafeTemplateError.UNDEFINED
    assert exc_info.value.positions == [("<anonymous template>", 2)]


def test_nested_include_positions_are_outer_to_inner(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("outer").render()

    assert exc_info.value.positions == [("OUTER", 2), ("INNER", 2)]


def test_nested_syntax_error_keeps_both_locations(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("outer_bad").render()

    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("OUTER_BAD", 2), ("BAD", 2)]


def test_missing_include_reports_outer_location_and_ignore_missing_falls_back(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("missing_include").render()

    assert exc_info.value.error_type == SafeTemplateError.NOT_FOUND
    assert exc_info.value.positions == [("MISSING_INCLUDE", 2)]

    assert safe_env.get_template("ignore_missing").render() == "one\n\nthree"


def test_macro_and_inheritance_frames(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("macros").render()

    assert exc_info.value.positions == [("MACROS", 3), ("MACROS", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("child").render()

    assert exc_info.value.positions == [
        ("CHILD", 1),
        ("PARENT", 2),
        ("CHILD", 3),
    ]


def test_host_exception_is_fully_redacted(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("filter").render(value="secret value")

    error = exc_info.value

    assert error.error_type == SafeTemplateError.OTHER
    assert error.positions == [("FILTER", 2)]
    assert error.__context__ is None
    assert error.__cause__ is None
    assert not hasattr(error, "secret_attribute")
    assert all("secret" not in repr(frame).lower() for frame in error.args)
    assert all("secret" not in repr(position).lower() for position in error.positions)


def test_traceback_contains_no_original_frames_or_sensitive_locals(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.from_string("a\n{% if %}", globals={"secret": "secret value"})

    for frame in inspect.getinnerframes(exc_info.value.__traceback__):
        if "/jinja2/" not in frame.filename:
            continue

        assert "secret value" not in repr(frame.frame.f_locals)
        assert frame.frame.f_locals.get("globals") is None
        assert frame.frame.f_locals.get("gs") is None
        assert frame.frame.f_locals.get("exc") is None

    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("filter").render(value="secret value")

    rendered = "".join(
        traceback.format_exception(
            type(exc_info.value), exc_info.value, exc_info.value.__traceback__
        )
    )

    library_rendered = "\n".join(
        line for line in rendered.splitlines() if "/jinja2/" in line
    )

    assert "SensitiveError" not in library_rendered
    assert "secret value" not in library_rendered
    assert "filter one" not in library_rendered
    assert "RuntimeError" not in library_rendered
    assert "explode" not in library_rendered

    for frame_info in inspect.getinnerframes(exc_info.value.__traceback__):
        if "/jinja2/" not in frame_info.filename:
            continue

        name = frame_info.frame.f_code.co_name
        locals = frame_info.frame.f_locals

        assert name in {"render", "render_async", "_raise_safe_error"}
        assert "secret value" not in repr(locals)
        assert locals.get("ctx") is None
        assert locals.get("exc") is None
        assert locals.get("kwargs", {}) == {}
        if "diagnostic" in locals:
            assert "secret" not in repr(locals["diagnostic"])


def test_safe_error_is_pickleable(safe_env):
    with pytest.raises(SafeTemplateError) as exc_info:
        safe_env.get_template("inner").render()

    copied = pickle.loads(pickle.dumps(exc_info.value))

    assert copied.error_type == exc_info.value.error_type
    assert copied.args == exc_info.value.args
    assert copied.positions == exc_info.value.positions
    assert copied.__context__ is None
    assert copied.__cause__ is None


def test_sync_stream_keeps_delivered_pieces_and_stops_after_error():
    env = Environment(
        loader=DictLoader(TEMPLATES),
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names=NAMES,
    )
    stream = env.get_template("inner").generate()

    assert next(stream) == "inner one\n"

    with pytest.raises(SafeTemplateError) as exc_info:
        next(stream)

    assert exc_info.value.error_type == SafeTemplateError.UNDEFINED
    assert exc_info.value.positions == [("INNER", 2)]

    with pytest.raises(StopIteration):
        next(stream)

    stream.close()


def test_async_stream_keeps_delivered_pieces_and_stops_after_error(safe_env):
    async def main():
        stream = safe_env.get_template("inner").generate_async()

        assert await stream.__anext__() == "inner one\n"

        with pytest.raises(SafeTemplateError) as exc_info:
            await stream.__anext__()

        assert exc_info.value.error_type == SafeTemplateError.UNDEFINED
        assert exc_info.value.positions == [("INNER", 2)]

        with pytest.raises(StopAsyncIteration):
            await stream.__anext__()

        await stream.aclose()

    asyncio.run(main())


def test_interleaved_async_streams_report_their_own_positions(safe_env):
    async def main():
        outer = safe_env.get_template("outer").generate_async()
        inner = safe_env.get_template("inner").generate_async()

        assert await outer.__anext__() == "outer before\n"
        assert await outer.__anext__() == "inner one\n"
        assert await inner.__anext__() == "inner one\n"

        with pytest.raises(SafeTemplateError) as outer_error:
            await outer.__anext__()

        with pytest.raises(SafeTemplateError) as inner_error:
            await inner.__anext__()

        assert outer_error.value.positions == [("OUTER", 2), ("INNER", 2)]
        assert inner_error.value.positions == [("INNER", 2)]

    asyncio.run(main())


def test_async_stream_cancellation_keeps_original_semantics(safe_env):
    async def main():
        stream = safe_env.get_template("inner").generate_async()
        assert await stream.__anext__() == "inner one\n"

        task = asyncio.ensure_future(stream.__anext__())
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task

        await stream.aclose()

    asyncio.run(main())


SAME_SOURCE = {"x": "one\n{{ missing }}\n", "bad": "a\n{% if %}\n"}


def test_prefix_loader_reports_full_logical_name():
    loader = PrefixLoader({"a": DictLoader(SAME_SOURCE), "b": DictLoader(SAME_SOURCE)})
    env = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={
            "a/x": "A_X",
            "b/x": "B_X",
            "a/bad": "A_BAD",
            "b/bad": "B_BAD",
        },
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/x").render()

    assert exc_info.value.positions == [("A_X", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("b/x").render()

    assert exc_info.value.positions == [("B_X", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/bad")

    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("A_BAD", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("b/bad")

    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("B_BAD", 2)]


def test_nested_prefix_loaders_keep_each_separator():
    inner = PrefixLoader({"a": DictLoader(SAME_SOURCE), "b": DictLoader(SAME_SOURCE)})
    loader = PrefixLoader({"p": inner}, delimiter=":")
    env = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={"p:a/x": "P_A_X", "p:b/x": "P_B_X"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("p:a/x").render()

    assert exc_info.value.positions == [("P_A_X", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("p:b/x").render()

    assert exc_info.value.positions == [("P_B_X", 2)]


def test_choice_loader_uses_the_matching_branch_name():
    loader = ChoiceLoader(
        [
            DictLoader({"x": "one\n{{ missing }}\n"}),
            DictLoader({"y": "a\n{% if %}\n"}),
        ]
    )
    env = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={"x": "X", "y": "Y"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("x").render()

    assert exc_info.value.positions == [("X", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("y")

    assert exc_info.value.positions == [("Y", 2)]


def test_unregistered_and_from_string_templates_stay_anonymous():
    env = Environment(
        loader=PrefixLoader({"a": DictLoader({"x": "one\n{{ missing }}\n"})}),
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={"a/x": "A_X"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.from_string("a\n{{ missing }}\n").render()

    assert exc_info.value.positions == [("<anonymous template>", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/x").render()

    assert exc_info.value.positions == [("A_X", 2)]


def test_module_loader_matches_source_loader_positions(tmp_path):
    source_loader = PrefixLoader(
        {"a": DictLoader(SAME_SOURCE), "b": DictLoader(SAME_SOURCE)}
    )
    names = {"a/x": "A_X", "b/x": "B_X", "a/bad": "A_BAD", "b/bad": "B_BAD"}
    Environment(loader=source_loader).compile_templates(tmp_path, zip=None)
    env = Environment(
        loader=ModuleLoader(tmp_path),
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names=names,
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/x").render()

    assert exc_info.value.positions == [("A_X", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("b/x").render()

    assert exc_info.value.positions == [("B_X", 2)]


def test_module_loader_reports_same_positions_as_source(tmp_path):
    names = {"a/outer": "OUTER", "b/inner": "INNER"}
    loader = PrefixLoader(
        {
            "a": DictLoader({"outer": "one\n{% include 'b/inner' %}\n"}),
            "b": DictLoader({"inner": "x\n{{ missing }}\n"}),
        }
    )
    source_env = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names=names,
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        source_env.get_template("a/outer").render()

    assert exc_info.value.positions == [("OUTER", 2), ("INNER", 2)]

    Environment(loader=loader).compile_templates(tmp_path, zip=None)
    module_env = Environment(
        loader=ModuleLoader(tmp_path),
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names=names,
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        module_env.get_template("a/outer").render()

    assert exc_info.value.positions == [("OUTER", 2), ("INNER", 2)]


def test_shared_source_and_bytecode_cache_keep_their_own_names(tmp_path):
    from jinja2 import FileSystemBytecodeCache

    shared = DictLoader(SAME_SOURCE)
    loader = PrefixLoader({"a": shared, "b": shared})
    names = {"a/x": "A_X", "b/x": "B_X", "a/bad": "A_BAD", "b/bad": "B_BAD"}
    first = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names=names,
        bytecode_cache=FileSystemBytecodeCache(str(tmp_path)),
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        first.get_template("a/x").render()

    assert exc_info.value.positions == [("A_X", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        first.get_template("b/bad")

    assert exc_info.value.positions == [("B_BAD", 2)]

    # A fresh environment reuses the bytecode but maps the names itself.
    second = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={
            "a/x": "ONE",
            "b/x": "TWO",
            "a/bad": "BAD_A",
            "b/bad": "BAD_B",
        },
        bytecode_cache=FileSystemBytecodeCache(str(tmp_path)),
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        second.get_template("b/x").render()

    assert exc_info.value.positions == [("TWO", 2)]

    with pytest.raises(SafeTemplateError) as exc_info:
        second.get_template("a/bad")

    assert exc_info.value.positions == [("BAD_A", 2)]


def test_interleaved_prefix_streams_report_their_own_names():
    env = Environment(
        loader=PrefixLoader(
            {"a": DictLoader(SAME_SOURCE), "b": DictLoader(SAME_SOURCE)}
        ),
        undefined=StrictUndefined,
        enable_async=True,
        safe_error_reporting=True,
        safe_template_names={"a/x": "A_X", "b/x": "B_X"},
    )

    async def main():
        a = env.get_template("a/x").generate_async()
        b = env.get_template("b/x").generate_async()

        assert await a.__anext__() == "one\n"
        assert await b.__anext__() == "one\n"

        with pytest.raises(SafeTemplateError) as a_error:
            await a.__anext__()

        with pytest.raises(SafeTemplateError) as b_error:
            await b.__anext__()

        assert a_error.value.positions == [("A_X", 2)]
        assert b_error.value.positions == [("B_X", 2)]

        await a.aclose()
        await b.aclose()

    asyncio.run(main())


def test_nested_includes_across_prefixes_report_each_name():
    loader = PrefixLoader(
        {
            "a": DictLoader({"outer": "one\n{% include 'b/inner' %}\n"}),
            "b": DictLoader({"inner": "x\n{{ missing }}\n"}),
        }
    )
    env = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={"a/outer": "OUTER", "b/inner": "INNER"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/outer").render()

    assert exc_info.value.positions == [("OUTER", 2), ("INNER", 2)]


def test_extends_and_import_across_prefixes_report_each_name():
    loader = PrefixLoader(
        {
            "a": DictLoader(
                {
                    "child": (
                        "{% extends 'b/parent' %}\n"
                        "{% block c %}\n{{ missing }}\n{% endblock %}\n"
                    ),
                    "importer": "{% import 'b/mac' as m %}\n{{ m.go() }}\n",
                }
            ),
            "b": DictLoader(
                {
                    "parent": "parent one\n{% block c %}x{% endblock %}\n",
                    "mac": "{% macro go() %}\n{{ missing }}\n{% endmacro %}",
                }
            ),
        }
    )
    env = Environment(
        loader=loader,
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={
            "a/child": "CHILD",
            "b/parent": "PARENT",
            "a/importer": "IMPORTER",
            "b/mac": "MAC",
        },
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/child").render()

    assert exc_info.value.positions == [
        ("CHILD", 1),
        ("PARENT", 2),
        ("CHILD", 3),
    ]

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/importer").render()

    assert exc_info.value.positions == [("IMPORTER", 2), ("MAC", 2)]


def test_distinct_positions_with_equal_public_name_and_line_are_kept():
    env = Environment(
        loader=DictLoader({"o": "{% include 'i' %}", "i": "{{ missing }}"}),
        undefined=StrictUndefined,
        safe_error_reporting=True,
        safe_template_names={"o": "SAME", "i": "SAME"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("o").render()

    assert exc_info.value.positions == [("SAME", 1), ("SAME", 1)]


def test_syntax_error_captured_by_several_loaders_is_recorded_once():
    loader = PrefixLoader({"a": ChoiceLoader([DictLoader({"bad": "a\n{% if %}\n"})])})
    env = Environment(
        loader=loader,
        safe_error_reporting=True,
        safe_template_names={"a/bad": "BAD"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/bad")

    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("BAD", 2)]


def test_nested_syntax_errors_across_prefixes_keep_each_name():
    loader = PrefixLoader(
        {
            "a": DictLoader({"outer": "{% include 'b/bad' %}"}),
            "b": DictLoader({"bad": "a\n{% if %}\n"}),
        }
    )
    env = Environment(
        loader=loader,
        safe_error_reporting=True,
        safe_template_names={"a/outer": "OUTER", "b/bad": "BAD"},
    )

    with pytest.raises(SafeTemplateError) as exc_info:
        env.get_template("a/outer").render()

    assert exc_info.value.error_type == SafeTemplateError.SYNTAX
    assert exc_info.value.positions == [("OUTER", 1), ("BAD", 2)]
