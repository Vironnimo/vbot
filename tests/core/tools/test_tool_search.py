"""Search contracts shared by catalog refresh and on-demand Tool ranking."""

from core.tools._tool_search import search_groups, search_tools


def test_search_groups_accepts_complete_ids_and_unique_labels_before_loading_catalogs() -> None:
    groups = {
        "mcp_work": "Godot",
        "mcp_work_files": "Files",
        "mcp_archive": "Archive files from Godot and Blender.",
        "mcp_home": "Files",
    }
    assert search_groups("godot screenshot", groups) == {"mcp_work"}
    assert search_groups("mcp_work and work files", groups) == {"mcp_work", "mcp_work_files"}
    assert search_groups("work files", groups) == {"mcp_work_files"}
    assert search_groups("mcp_work files", groups) == {"mcp_work"}
    assert search_groups("work_files", groups) == {"mcp_work_files"}
    assert not search_groups("files for blender artwork", groups)
    for name in ("list_files", "list-files", "list.files", "list/files", "list:files"):
        assert not search_groups(name, {"mcp_files": ""})


def test_group_restricts_action_matches_even_when_another_app_has_the_requested_action() -> None:
    definitions = {
        "a": {"group": "mcp_work", "group_summary": "Godot", "name": "getScreenshot"},
        "b": {"group": "mcp_blender", "name": "execute_blender_code"},
        "c": {"name": "render_screenshot"},
        "d": {"group": "mcp_scene", "name": "get_scene_info"},
        "e": {"group": "mcp_blender", "name": "get_scene_info"},
    }
    assert search_tools("godot screenshot", definitions) == ["a"]
    assert search_tools("blender render", definitions) == []
    assert search_tools("mcp_blender", definitions) == ["b", "e"]
    assert search_tools("mcp_blender get_scene_info", definitions) == ["e"]
    assert search_tools("mcp_blender scene", definitions) == ["e"]


def test_app_search_prefers_task_tools_and_supports_explicit_catalog_kinds() -> None:
    app = {"group": "mcp_editor"}
    definitions = {
        "notes": {**app, "name": "release_notes", "search_kind": "prompt"},
        "complete": {**app, "name": "completion/complete", "search_kind": "operation"},
        "project": {**app, "name": "project", "search_kind": "template"},
        "create": {**app, "name": "publish_prompt", "description": "Publish release notes."},
    }
    assert search_tools("editor", definitions) == ["create", "complete", "notes", "project"]
    assert search_tools("editor release notes", definitions) == ["create", "notes"]
    assert search_tools("editor prompts", definitions)[0] == "notes"
    assert search_tools("editor release notes prompt", definitions)[0] == "notes"
    assert search_tools("editor operations", definitions) == ["complete"]
    assert search_tools("editor templates", definitions) == ["project"]


def test_resource_terms_can_match_but_rank_below_a_description() -> None:
    definitions: dict[str, dict[str, object]] = {
        "a": {
            "name": "resources/read",
            "search_kind": "resource",
            "search_terms": "scene test://scene Active editor state\nitem test://shaders/metal",
        },
        "b": {"name": "inspect", "description": "Inspect shaders."},
        "c": {"name": "compile", "parameters": {"properties": {"shader": {}}}},
    }
    assert search_tools("shader", definitions) == ["b", "a"]
    assert search_tools("metal", definitions) == ["a"]
    assert search_tools("resources", definitions) == ["a"]
