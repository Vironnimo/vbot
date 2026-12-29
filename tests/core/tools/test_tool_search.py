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
    assert search_groups("work files and mcp_work", groups) == {"mcp_work", "mcp_work_files"}
    assert search_groups("Godot and mcp_work_files", groups) == {"mcp_work", "mcp_work_files"}
    assert search_groups("Godot and work files and mcp_home", groups) == {
        "mcp_work",
        "mcp_work_files",
        "mcp_home",
    }
    assert search_groups("Godot mcp_work_files", groups) == {"mcp_work_files"}
    assert search_groups("work files", groups) == {"mcp_work_files"}
    assert search_groups("mcp_work files", groups) == {"mcp_work"}
    assert search_groups("work_files", groups) == {"mcp_work_files"}
    assert not search_groups("files for blender artwork", groups)
    labels = {"mcp_plan": "Ku\u0308chenplan", "mcp_lists": "Geräteliste", "mcp_gera": ""}
    assert search_groups("Küchenplan", labels) == {"mcp_plan"}
    assert search_groups("Gera\u0308teliste", labels) == {"mcp_lists"}
    assert not search_groups("Kuchenplan", labels)
    # Every spelling of one name finds the app. An exact spelling decides between two.
    home = {"mcp_home_assistant": "", "mcp_time": ""}
    for name in ("home assistant", "home-assistant", "Home_Assistant", "homeassistant"):
        assert search_groups(f"{name} lights", home) == {"mcp_home_assistant"}
        assert search_groups(f"{name} and mcp_time", home) == set(home)
    home["mcp_homeassistant"] = ""
    assert search_groups("home-assistant and mcp_time", home) == {"mcp_time"}
    assert search_groups("home_assistant and mcp_time", home) == {"mcp_home_assistant", "mcp_time"}
    assert search_groups("home_assistant lights", home) == {"mcp_home_assistant"}
    assert not search_groups("home-assistant lights", home)
    for name in ("list_files", "list-files", "list.files", "list/files", "list:files"):
        assert not search_groups(name, {"mcp_files": ""})


def test_group_restricts_action_matches_even_when_another_app_has_the_requested_action() -> None:
    definitions: dict[str, dict[str, object]] = {
        "a": {"groups": {"mcp_work": "Godot"}, "name": "getScreenshot"},
        "b": {"groups": {"mcp_blender": ""}, "name": "execute_blender_code"},
        "c": {"name": "render_screenshot"},
        "d": {"groups": {"mcp_scene": ""}, "name": "get_scene_info"},
        "e": {"groups": {"mcp_blender": ""}, "name": "get_scene_info"},
    }
    assert search_tools("godot screenshot", definitions) == ["a"]
    assert search_tools("blender render", definitions) == []
    assert search_tools("mcp_blender", definitions) == ["b", "e"]
    assert search_tools("mcp_blender get_scene_info", definitions) == ["e"]
    assert search_tools("mcp_blender scene", definitions) == ["e"]
    # A Tool spelled out in the query comes first, also next to an app's name.
    # Another app's action of that name stays out.
    assert search_tools("render_screenshot for godot", definitions) == ["c", "a"]
    assert search_tools("godot get_scene_info", definitions) == ["a"]


def test_exact_action_names_keep_priority_across_unicode_spellings() -> None:
    app = {"groups": {"mcp_work": ""}}
    definitions = {
        "plan": {**app, "name": "Küchenplan"},
        "open": {**app, "name": "Ku\u0308che_laden"},
        "other": {**app, "name": "update", "description": "Küchenplan. Küche laden."},
    }
    assert search_tools("Ku\u0308chenplan", definitions) == ["plan"]
    assert search_tools("Küche_laden", definitions) == ["open"]
    assert search_tools("Küche_laden update", definitions) == ["open", "other"]


def test_an_app_named_like_a_common_word_does_not_hide_other_tools() -> None:
    definitions: dict[str, dict[str, object]] = {
        "save": {
            "groups": {"mcp_memory": ""},
            "name": "create_entities",
            "description": "Save facts.",
        },
        "open": {"groups": {"mcp_memory": ""}, "name": "open_nodes"},
        "other": {"groups": {"mcp_disk": ""}, "name": "save_memory"},
        "memory": {"name": "memory", "description": "Remember things for later."},
        "write": {"name": "write", "description": "Save a file."},
    }
    assert set(search_tools("save something to memory", definitions)) == {"save", "memory"}
    assert search_tools("remember in memory", definitions) == ["memory"]
    assert search_tools("mcp_memory save", definitions) == ["save"]
    assert search_tools("mcp_memory remember", definitions) == []


def test_app_search_prefers_task_tools_and_supports_explicit_catalog_kinds() -> None:
    app = {"groups": {"mcp_editor": ""}}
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
