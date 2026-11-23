"""Unit tests for the Synth network HTML parser (`backend.parsing.synth`)."""

from __future__ import annotations

import json

import pytest

from backend.parsing.synth import parse_synth_page


def _build_synth_html(
    *,
    nodes: object | None = None,
    items: object | None = None,
    skills: object | None = None,
    points: object | None = None,
    res: object | None = None,
    extra: str = "beta:false,sid:'REDACTED_TEST',swapCost:0,swapCostText:\"kostenlos\",mode:'',",
) -> str:
    default_nodes = [
        {"id": 0, "name": "root", "parent": [], "children": [1, 2], "grade": 0},
        {"id": 1, "name": "res1_up", "parent": [0], "children": [3], "grade": 0},
        {"id": 2, "name": "asteroid_resource_warp", "parent": [0], "children": [], "grade": 6},
        {"id": 3, "name": "prod_up", "parent": [1], "children": [], "grade": 0},
    ]
    default_items = {
        "res1_up": {
            "descr": "Increase Pigiron production by %1.",
            "category": "mine",
            "upgrade": {"1": 1, "2": 2, "3": 4, "4": 10, "5": 15, "6": 25},
            "rule": {"max": "endless", "sum": "add"},
        },
        "prod_up": {
            "descr": "Increase total resource production by %1.",
            "category": "mine",
            "upgrade": {"1": 1, "2": 2, "3": 4, "4": 10, "5": 15, "6": 25},
            "rule": {"max": "endless", "sum": "add"},
        },
        "asteroid_resource_warp": {
            "binary": 1,
            "tier_on_unlock": 6,
            "descr": "Warp resources to an asteroid without teleporters.",
            "category": "colony",
        },
    }
    default_skills = [[1, 1, 0], [2, 0, 5]]
    default_points = {
        "deleted": False,
        "premium": 0,
        "vacation": 3,
        "virulent": 5,
        "array": 0,
        "synth": 0,
        "points": 8,
        "used": 1,
        "free": 7,
    }
    default_res = [125000, 0, 0, 0, 0, 0]

    parts: list[str] = []
    if extra:
        parts.append(extra.rstrip(","))
    if nodes is not None:
        parts.append(f"nodes:{json.dumps(nodes)}")
    else:
        parts.append(f"nodes:{json.dumps(default_nodes)}")
    if items is not None:
        parts.append(f"items:{json.dumps(items)}")
    else:
        parts.append(f"items:{json.dumps(default_items)}")
    if skills is not None:
        parts.append(f"skills:{json.dumps(skills)}")
    else:
        parts.append(f"skills:{json.dumps(default_skills)}")
    if points is not None:
        parts.append(f"points:{json.dumps(points)}")
    else:
        parts.append(f"points:{json.dumps(default_points)}")
    if res is not None:
        parts.append(f"res:{json.dumps(res)}")
    else:
        parts.append(f"res:{json.dumps(default_res)}")
    parts.append("resetTitle:'Network is being reset',i18n:{grade:'Grade',brace_test:'{not json}'}")
    return f"<html><body><script>window.SI_TPL=window.SI_TPL||{{}};SI_TPL.synth={{{','.join(parts)}}};</script></body></html>"


def test_parse_synth_page_valid_literal_with_binary_items_and_skills() -> None:
    html = _build_synth_html()
    state = parse_synth_page(html)
    assert state is not None
    assert state.root_id == 0
    assert len(state.nodes) == 4
    assert state.nodes[0].id == 0 and state.nodes[0].children == (1, 2)
    assert state.nodes[1].parent == (0,) and state.nodes[1].children == (3,)
    assert state.items["prod_up"].upgrade["1"] == 1.0
    assert state.items["asteroid_resource_warp"].upgrade == {}
    assert state.items["asteroid_resource_warp"].category == "colony"
    assert len(state.skills) == 2
    assert state.skills[0].node_id == 1 and state.skills[0].is_on is True and state.skills[0].grade == 0
    assert state.skills[1].node_id == 2 and state.skills[1].is_on is False and state.skills[1].grade == 5
    # Only is_on==True non-root skills are active.
    assert state.active_ids == (1,)
    assert state.points.points == 8
    assert state.points.used == 1
    assert state.points.free == 7
    assert state.points.deleted is False
    assert state.points.vacation == 3
    assert state.points.virulent == 5
    assert state.energy == 125000


def test_parse_synth_page_preserves_reset_flag_and_countdown() -> None:
    html = _build_synth_html(
        skills=[],
        points={"deleted": True, "deleteLeft": 259200, "points": 8, "used": 0, "free": 8},
    )
    state = parse_synth_page(html)
    assert state is not None
    assert state.points.deleted is True
    assert state.points.delete_left == 259200
    assert state.active_ids == ()


@pytest.mark.parametrize(
    "bad_html",
    [
        None,
        "",
        12345,
        {"html": "not a string"},
        "<html><body>No synth script here</body></html>",
        "<script>SI_TPL.synth={nodes:[</script>",
        "<script>SI_TPL.synth={nodes:[],items:{},skills:[],points:{},res:[0]};</script>",
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[],points:{"points":1,"used":0,"free":1}};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":1,"name":"res1_up"}],items:{},skills:[],points:{"points":1,"used":0,"free":1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"},{"id":0,"name":"dup"}],items:{},skills:[],points:{"points":1,"used":0,"free":1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:"bad",skills:[],points:{"points":1,"used":0,"free":1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[[1,2,0]],points:{"points":1,"used":0,"free":1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[[1,1,9]],points:{"points":1,"used":0,"free":1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[],points:{"points":true,"used":0,"free":1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[],points:{"points":1,"used":0,"free":-1},res:[0]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[],points:{"points":1,"used":0,"free":1},res:[]};</script>',
        '<script>SI_TPL.synth={nodes:[{"id":0,"name":"root"}],items:{},skills:[],points:{"points":1,"used":0,"free":1},res:[-5]};</script>',
        '<script>SI_TPL.synth={nodes:INVALID_JSON,items:{},skills:[],points:{"points":1,"used":0,"free":1},res:[0]};</script>',
    ],
)
def test_parse_synth_page_odd_or_missing_data_returns_none(bad_html: object) -> None:
    assert parse_synth_page(bad_html) is None
