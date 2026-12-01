import ast
from pathlib import Path


STATS_PATH = (
    Path(__file__).resolve().parents[1]
    / "ktem"
    / "pages"
    / "resources"
    / "statistics.py"
)


def _load_helpers():
    module_ast = ast.parse(STATS_PATH.read_text(encoding="utf-8"))
    wanted = {"_message_pair", "_like_entry_parts"}
    selected: list[ast.stmt] = [
        node
        for node in module_ast.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]
    helper_module = ast.Module(body=selected, type_ignores=[])
    ast.fix_missing_locations(helper_module)
    namespace = {}
    exec(compile(helper_module, str(STATS_PATH), "exec"), namespace)
    return namespace


def test_like_entry_accepts_tuple_index_from_gradio_like_data():
    helpers = _load_helpers()

    assert helpers["_like_entry_parts"]([(2, 1), "Frage", False]) == (2, "Frage", False)


def test_like_entry_accepts_dict_shape():
    helpers = _load_helpers()

    assert helpers["_like_entry_parts"](
        {"index": [3, 1], "value": "Frage", "liked": True}
    ) == (3, "Frage", True)


def test_message_pair_handles_pair_dict_and_out_of_range():
    helpers = _load_helpers()
    message_pair = helpers["_message_pair"]

    assert message_pair([["Frage", "Antwort"]], 0) == ("Frage", "Antwort")
    assert message_pair([{"content": "Hallo"}], 0) == ("Hallo", "")
    assert message_pair([["Frage", "Antwort"]], (0, 1)) == ("", "")
    assert message_pair([["Frage", "Antwort"]], 9) == ("", "")
