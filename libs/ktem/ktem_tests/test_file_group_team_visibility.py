import ast
from pathlib import Path
from types import SimpleNamespace


UI_PATH = Path(__file__).resolve().parents[1] / "ktem" / "index" / "file" / "ui.py"


def _load_visibility_helpers():
    module_ast = ast.parse(UI_PATH.read_text(encoding="utf-8"))
    wanted = {
        "_normalize_source_team_ids",
        "_source_team_ids",
        "_source_visible_to_actor",
        "_file_list_visible_global_team_ids",
        "_file_list_team_filter_choices",
    }
    selected: list[ast.stmt] = [
        node
        for node in module_ast.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    helper_module = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(helper_module)
    namespace = {}
    exec(compile(helper_module, str(UI_PATH), "exec"), namespace)
    return namespace


def test_file_visibility_uses_inherited_group_team_ids_before_owner_scope():
    helpers = _load_visibility_helpers()
    is_visible = helpers["_source_visible_to_actor"]

    source = SimpleNamespace(id="file-1", note={}, user="team-user")
    actor = SimpleNamespace(team_ids=["own-team"])

    assert not is_visible(
        source,
        actor,
        global_team_ids=set(),
        scope_user_ids=["team-user"],
        team_ref_map=None,
        group_team_map={"file-1": {"other-team"}},
    )


def test_file_visibility_allows_inherited_global_group_team():
    helpers = _load_visibility_helpers()
    is_visible = helpers["_source_visible_to_actor"]

    source = SimpleNamespace(id="file-1", note={}, user="other-user")
    actor = SimpleNamespace(team_ids=["own-team"])

    assert is_visible(
        source,
        actor,
        global_team_ids={"global-team"},
        scope_user_ids=["own-user"],
        team_ref_map=None,
        group_team_map={"file-1": {"global-team"}},
    )


def test_file_list_hides_unassigned_global_teams_by_default():
    helpers = _load_visibility_helpers()
    visible_global_teams = helpers["_file_list_visible_global_team_ids"]

    actor = SimpleNamespace(team_ids=["own-team"], is_admin=False)

    assert visible_global_teams(actor, "", {"global-team"}) == set()


def test_file_list_shows_directly_assigned_global_teams_by_default():
    helpers = _load_visibility_helpers()
    visible_global_teams = helpers["_file_list_visible_global_team_ids"]

    actor = SimpleNamespace(team_ids=["own-team", "global-team"], is_admin=False)

    assert visible_global_teams(actor, "", {"global-team"}) == {"global-team"}


def test_file_list_team_filter_can_select_unassigned_global_team():
    helpers = _load_visibility_helpers()
    visible_global_teams = helpers["_file_list_visible_global_team_ids"]

    actor = SimpleNamespace(team_ids=["own-team"], is_admin=False)

    assert visible_global_teams(actor, "global-team", {"global-team"}) == {"global-team"}


def test_file_list_team_filter_choices_include_global_teams():
    helpers = _load_visibility_helpers()
    filter_choices = helpers["_file_list_team_filter_choices"]

    actor = SimpleNamespace(team_ids=["own-team"], is_admin=False)
    teams = [
        SimpleNamespace(id="own-team", name="Eigenes Team"),
        SimpleNamespace(id="global-team", name="Globales Team"),
    ]

    assert filter_choices(actor, teams, {"global-team"}) == [
        ("Meine Teams", ""),
        ("Eigenes Team", "own-team"),
        ("Globales Team", "global-team"),
    ]


def test_file_ui_visibility_call_sites_pass_group_team_map():
    module_ast = ast.parse(UI_PATH.read_text(encoding="utf-8"))
    required_functions = {
        "selected_file_team_choices",
        "save_selected_file_teams",
        "_visible_source_ids_for_actor",
        "download_single_file",
        "download_single_file_simple",
        "list_file",
        "retrieve_selected_file_ids",
        "load_files",
    }
    checked_calls = 0
    missing = []

    for node in ast.walk(module_ast):
        if not isinstance(node, ast.FunctionDef) or node.name not in required_functions:
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            if not isinstance(call.func, ast.Name) or call.func.id != "_source_visible_to_actor":
                continue
            checked_calls += 1
            has_group_arg = len(call.args) >= 6 or any(
                keyword.arg == "group_team_map" for keyword in call.keywords
            )
            if not has_group_arg:
                missing.append((node.name, call.lineno))

    assert checked_calls >= 7
    assert missing == []
