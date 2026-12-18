from pathlib import Path

from akash_llm.coding_agent import CodeEdit, apply_verified_file_edit, apply_yaml_config_updates


def test_safe_edit_and_rollback(tmp_path: Path):
    f = tmp_path / "mod.py"
    f.write_text("VALUE = 1\n", encoding="utf-8")
    envf = tmp_path / ".env"
    envf.write_text("SECRET=1\n", encoding="utf-8")

    # .env is blocked
    assert apply_verified_file_edit(tmp_path, ".env", [CodeEdit(target="1", replacement="2")])["ok"] is False

    # Failing test gate triggers rollback
    res_fail = apply_verified_file_edit(
        tmp_path,
        "mod.py",
        [CodeEdit(target="VALUE = 1", replacement="VALUE = 2")],
        run_tests_gate=True,
        test_runner=lambda _: (False, "failed"),
    )
    assert res_fail["ok"] is False and res_fail["rolled_back"] is True
    assert f.read_text(encoding="utf-8") == "VALUE = 1\n"

    # Passing test gate commits edit and produces diff
    res_ok = apply_verified_file_edit(
        tmp_path,
        "mod.py",
        [CodeEdit(target="VALUE = 1", replacement="VALUE = 2")],
        run_tests_gate=True,
        test_runner=lambda _: (True, "1 passed"),
    )
    assert res_ok["ok"] is True and "+VALUE = 2" in res_ok["diff"]


def test_yaml_config_update(tmp_path: Path):
    y = tmp_path / "cfg.yaml"
    y.write_text("max_lots: 1\n", encoding="utf-8")
    res = apply_yaml_config_updates(y, tmp_path / "bak", {"max_lots": 2}, allowed_keys={"max_lots"})
    assert res["ok"] is True
    assert "max_lots: 2" in y.read_text(encoding="utf-8")
