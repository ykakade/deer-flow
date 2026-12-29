"""Keyword-first search for deferred tools."""

import pytest
from langchain_core.tools import StructuredTool

from deerflow.tools.builtins.tool_search import DeferredToolCatalog, build_tool_search_tool
from deerflow.tools.mcp_metadata import tag_mcp_tool


def make_tool(name, description="A deferred tool."):
    return StructuredTool.from_function(lambda query="": query, name=name, description=description)


@pytest.mark.parametrize("query", ["keywords:notebook jupyter", "keywords:JUPYTER notebook", "keywords: notebook\tJupyter notebook "])
def test_keywords_find_reordered_notebook_intent(query):
    notebook = make_tool("jupyter_notebook", "Create and edit notebooks in Jupyter")
    catalog = DeferredToolCatalog((make_tool("unrelated"), notebook))
    assert catalog.search(query) == [notebook]


def test_keywords_rank_coverage_then_name_hits_with_stable_ties():
    partial = make_tool("notebook")
    description = make_tool("editor", "Jupyter notebook")
    mixed = make_tool("jupyter", "Edit a notebook")
    first = make_tool("jupyter_notebook")
    second = make_tool("notebook_jupyter")
    catalog = DeferredToolCatalog((partial, description, mixed, first, second))
    expected = [first, second, mixed, description, partial]
    assert catalog.search("notebook jupyter") == expected
    assert catalog.search("keywords:jupyter notebook") == expected
    assert catalog.search("keywords:jupyter jupyter notebook") == expected


@pytest.mark.parametrize("query", ["keywords:", "keywords:   ", "keywords:unmatched"])
def test_keywords_empty_and_unmatched_return_empty(query):
    assert DeferredToolCatalog((make_tool("jupyter_notebook"),)).search(query) == []


def test_keywords_treat_regex_metacharacters_literally():
    literal = make_tool("literal", "Use a+b and [draft]")
    other = make_tool("aaab", "draft")
    catalog = DeferredToolCatalog((other, literal))
    assert catalog.search("keywords:a+b [draft]") == [literal]
    assert catalog.search("keywords:.*") == []
    assert catalog.search("a+b") == [other]


def test_keywords_casefold_unicode():
    tool = make_tool("strasse", "笔记本")
    assert DeferredToolCatalog((tool,)).search("keywords:STRAẞE 笔记本") == [tool]


def test_keywords_cap_preserves_catalog_order():
    tools = tuple(make_tool(f"notebook_{i}") for i in range(8))
    catalog = DeferredToolCatalog(tools)
    assert catalog.search("keywords:notebook") == list(tools[:5])
    assert catalog.search("select:" + ",".join(t.name for t in tools)) == list(tools)
    assert catalog.search("select:NOTEBOOK_0") == []


@pytest.mark.parametrize("prefix", ["", "keywords:"])
def test_keywords_bound_query_characters_and_unique_terms(prefix):
    target = make_tool("target")
    catalog = DeferredToolCatalog((target,))
    assert catalog.search(prefix + "x" * 256 + " target") == []
    assert catalog.search(prefix + " ".join(f"x{i}" for i in range(16)) + " target") == []
    assert catalog.search(prefix + "x " * 16 + "target") == [target]


def test_exact_id_precedes_regex_and_partial_matches():
    partial = make_tool("getXusers")
    exact = make_tool("get.users")
    catalog = DeferredToolCatalog((partial, exact))
    assert catalog.search("get.users") == [exact]
    assert catalog.search("GET.USERS") == [partial, exact]
    assert catalog.search("regex:get.users") == [partial, exact]


def test_service_term_counts_once_as_coverage_for_unprefixed_tools():
    other = make_tool("get_new_users")
    tagged = make_tool("lookup", "New users by game")
    tag_mcp_tool(tagged, server_name="Analytics", transport="stdio")
    catalog = DeferredToolCatalog((other, tagged))
    assert catalog.search("analytics NEW users analytics") == [tagged, other]
    assert catalog.search("keywords:analytics") == [tagged]
    assert catalog.search("analytic") == []
    assert catalog.search("stdio") == []


def test_regex_phrase_and_required_name_ranking():
    tool = make_tool("jupyter_notebook", "Create and edit notebooks in Jupyter")
    catalog = DeferredToolCatalog((tool,))
    assert catalog.search("regex:notebook jupyter") == []
    assert catalog.search("regex:edit notebooks") == [tool]
    assert catalog.search("regex:  ") == []
    assert catalog.search("jupyter.*notebook") == [tool]
    assert catalog.search("+jupyter notebook") == [tool]


@pytest.mark.parametrize("query", ["notebook jupyter", "keywords:notebook jupyter"])
def test_keywords_promote_full_schema_through_tool_call(query):
    notebook = make_tool("jupyter_notebook", "Create and edit notebooks in Jupyter")
    catalog = DeferredToolCatalog((notebook,))
    search = build_tool_search_tool(catalog)
    result = search.invoke({"type": "tool_call", "id": "keyword-call", "name": "tool_search", "args": {"query": query}})
    assert result.update["promoted"] == {"catalog_hash": catalog.hash, "names": [notebook.name]}
    assert '"name": "jupyter_notebook"' in result.update["messages"][0].content
