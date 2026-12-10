#!/usr/local/autopkg/python
"""Unit tests for JamfUploaderBase.get_path_to_file() and find_assets_in_parent_repos.

Run with:
    /usr/local/autopkg/python _tests/test_get_path_to_file.py
"""

import os
import sys
import tempfile

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(__file__), "..", "JamfUploaderProcessors", "JamfUploaderLib"
    ),
)

import JamfUploaderBase as base  # pylint: disable=import-error, wrong-import-position

ProcessorError = base.ProcessorError


class _Obj(base.JamfUploaderBase):
    """Real get_path_to_file() with output stubbed and no Processor.__init__"""

    def __init__(self, env):
        self.env = env

    def output(self, *args, **kwargs):
        pass


def _touch(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("x")
    return path


def _setup(tmp):
    """repo_a holds the parent recipe, repo_b holds a non-override child recipe"""
    repo_a = os.path.join(tmp, "repo_a")
    repo_b = os.path.join(tmp, "repo_b")
    # put them in unrelated parents so sibling matching cannot find repo_a's files
    os.makedirs(os.path.join(tmp, "x", "b_recipes"))
    repo_b = os.path.join(tmp, "x", "repo_b")
    os.makedirs(os.path.join(repo_b, "child"))
    os.makedirs(os.path.join(repo_a, "parent"))
    return repo_a, repo_b


def _env(repo_a, repo_b, flag):
    env = {
        "RECIPE_DIR": os.path.join(repo_b, "child"),
        "RECIPE_SEARCH_DIRS": [repo_b, repo_a],
        "PARENT_RECIPES": [os.path.join(repo_a, "parent", "p.jamf.recipe.yaml")],
    }
    if flag:
        env["find_assets_in_parent_repos"] = "True"
    return env


def test_flag_off_not_found():
    with tempfile.TemporaryDirectory() as tmp:
        a, b = _setup(tmp)
        _touch(os.path.join(a, "assets", "t.xml"))
        try:
            _Obj(_env(a, b, False)).get_path_to_file("t.xml")
        except ProcessorError:
            return
        raise AssertionError("expected ProcessorError with flag off")


def test_flag_on_found():
    with tempfile.TemporaryDirectory() as tmp:
        a, b = _setup(tmp)
        expected = _touch(os.path.join(a, "assets", "t.xml"))
        got = _Obj(_env(a, b, True)).get_path_to_file("t.xml")
        assert got == expected, got


def test_nearest_wins():
    with tempfile.TemporaryDirectory() as tmp:
        a, b = _setup(tmp)
        _touch(os.path.join(a, "assets", "t.xml"))
        # recipe's own repo (nearest) is searched before the parent's repo
        expected = _touch(os.path.join(b, "elsewhere", "t.xml"))
        os.makedirs(os.path.join(tmp, "other"), exist_ok=True)
        env = _env(a, b, True)
        env["RECIPE_SEARCH_DIRS"] = [a, b]  # order must not matter
        got = _Obj(env).get_path_to_file("t.xml")
        assert got == expected, got


def test_existing_steps_take_precedence():
    with tempfile.TemporaryDirectory() as tmp:
        a, b = _setup(tmp)
        _touch(os.path.join(a, "assets", "t.xml"))
        expected = _touch(os.path.join(b, "child", "t.xml"))
        got = _Obj(_env(a, b, True)).get_path_to_file("t.xml")
        assert got == expected, got


def test_unrelated_repos_not_searched():
    with tempfile.TemporaryDirectory() as tmp:
        a, b = _setup(tmp)
        unrelated = os.path.join(tmp, "unrelated")
        _touch(os.path.join(unrelated, "t.xml"))
        env = _env(a, b, True)
        env["RECIPE_SEARCH_DIRS"] = [b, a, unrelated]
        try:
            _Obj(env).get_path_to_file("t.xml")
        except ProcessorError:
            return
        raise AssertionError("file in an unrelated repo must not be found")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"PASS {name}")
