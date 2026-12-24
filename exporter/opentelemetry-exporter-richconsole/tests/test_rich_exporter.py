# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

import pytest
from rich.text import Text
from rich.tree import Tree

import opentelemetry.trace
from opentelemetry.exporter.richconsole import RichConsoleSpanExporter
from opentelemetry.sdk import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExportResult
from opentelemetry.trace import Status, StatusCode


@pytest.fixture(name="span_processor")
def fixture_span_processor():
    exporter = RichConsoleSpanExporter()
    span_processor = BatchSpanProcessor(exporter)

    yield span_processor

    span_processor.shutdown()


@pytest.fixture(name="tracer_provider")
def fixture_tracer_provider(span_processor):
    tracer_provider = trace.TracerProvider()
    tracer_provider.add_span_processor(span_processor)

    yield tracer_provider


def test_span_exporter(tracer_provider, span_processor, capsys):
    tracer = tracer_provider.get_tracer(__name__)
    span = tracer.start_span("test_span")

    span.set_attribute("key", "V4LuE")
    span.end()
    span_processor.force_flush()
    captured = capsys.readouterr()

    assert "V4LuE" in captured.out


def walk_tree(root: Tree) -> int:
    # counts the amount of spans in a tree that contains a span
    return sum(walk_tree(child) for child in root.children) + int("span" in root.label)


def test_multiple_traces(tracer_provider):
    exporter = RichConsoleSpanExporter()
    tracer = tracer_provider.get_tracer(__name__)
    with tracer.start_as_current_span("parent_1") as parent_1:
        with tracer.start_as_current_span("child_1") as child_1:
            pass

    with tracer.start_as_current_span("parent_2") as parent_2:
        pass

    trees = exporter.spans_to_tree((parent_2, parent_1, child_1))
    # asserts that we have all traces
    assert len(trees) == 2
    traceid_1 = opentelemetry.trace.format_trace_id(parent_1.context.trace_id)

    assert traceid_1 in trees

    assert opentelemetry.trace.format_trace_id(parent_2.context.trace_id) in trees

    # asserts that we have exactly the number of spans we exported
    assert sum(walk_tree(tree) for tree in trees.values()) == 3

    # assert that the relationship is correct
    assert parent_1.name in trees[traceid_1].children[0].label
    assert any(child_1.name in child.label for child in trees[traceid_1].children[0].children)
    assert not any(parent_1.name in child.label for child in trees[traceid_1].children[0].children)
    assert not any(parent_2.name in child.label for child in trees[traceid_1].children[0].children)


@pytest.mark.timeout(30)
def test_no_deadlock(tracer_provider):
    # non-regression test for https://github.com/open-telemetry/opentelemetry-python-contrib/issues/3254

    tracer = tracer_provider.get_tracer(__name__)
    with tracer.start_as_current_span("parent"):
        with tracer.start_as_current_span("child") as child:
            pass

    RichConsoleSpanExporter.spans_to_tree((child,))


def test_suppress_resource(span_processor):
    attributes = {"resource.key": "resource.value"}
    resource = Resource(attributes)
    tracer_provider = trace.TracerProvider(resource=resource)
    tracer_provider.add_span_processor(span_processor)
    tracer = tracer_provider.get_tracer(__name__)

    with tracer.start_as_current_span("parent") as parent:
        with tracer.start_as_current_span("child") as child:
            pass

    trees = RichConsoleSpanExporter.spans_to_tree((parent, child), suppress_resource=True)
    assert len(trees) == 1

    nodes = [next(t for t in trees.values())]
    for node in nodes:
        label = node.label
        if isinstance(label, Text):
            label = label.plain

        assert "resource" not in label.lower()

        nodes.extend(node.children)


def test_span_data_with_markup_brackets(capsys):
    exporter = RichConsoleSpanExporter()
    resource = Resource({"res[k]": "res[/v]"})
    tracer_provider = trace.TracerProvider(resource=resource)
    tracer = tracer_provider.get_tracer(__name__)

    with tracer.start_as_current_span("GET /items[id]") as parent:
        parent.set_attribute("closing_tag", "a[/b]c")
        parent.set_attribute("attr[key]", "[bold]val")
        parent.set_status(Status(StatusCode.ERROR, "failed [/red] [bold]here"))
        parent.add_event("evt[name]", {"ev[k]": "ev[/v]"})
        with tracer.start_as_current_span("POST /items[/b]") as child:
            pass

    result = exporter.export((parent, child))
    assert result == SpanExportResult.SUCCESS

    captured = capsys.readouterr().out
    for expected in (
        "GET /items[id]",
        "POST /items[/b]",
        "a[/b]c",
        "attr[key] : [bold]val",
        "failed [/red] [bold]here",
        "evt[name]",
        "ev[k] : ev[/v]",
        "res[k] : res[/v]",
    ):
        assert expected in captured
