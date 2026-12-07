import pytest

from trace_capture.attr_map import AttrMap, load_attr_map


def test_each_field_takes_one_name_or_a_list(tmp_path):
    (tmp_path / "m.yaml").write_text("tenant: org_id\nroles: [app.user.roles, user_roles]\nread_tools: search_docs\n")
    am = load_attr_map(tmp_path / "m.yaml")
    assert am.tenant == ("org_id",)
    assert am.roles == ("app.user.roles", "user_roles")
    assert am.read_tools == ("search_docs",)
    assert am.data == ("app.data.version", "data_version")  # default kept


def test_unknown_keys_and_bad_files_are_errors(tmp_path):
    (tmp_path / "typo.yaml").write_text("tennant: org_id\n")
    with pytest.raises(ValueError, match=r"unknown keys \['tennant'\]"):
        load_attr_map(tmp_path / "typo.yaml")
    (tmp_path / "list.yaml").write_text("- tenant\n")
    with pytest.raises(ValueError, match="expected a mapping"):
        load_attr_map(tmp_path / "list.yaml")
    assert load_attr_map(_empty(tmp_path)) == AttrMap()


def _empty(tmp_path):
    p = tmp_path / "empty.yaml"
    p.write_text("")
    return p


def test_side_effects():
    am = AttrMap(read_tools=["search_docs"], write_tools="move_board")
    assert am.side_effect("search_docs") == "read"
    assert am.side_effect("move_board") == "write"
    assert am.side_effect("send_email") == "unknown"
