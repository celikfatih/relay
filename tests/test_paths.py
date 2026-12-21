import json

import pytest

from relay import RelayError
from relay.paths import PathMapper, parse_mapping

MAPPER = PathMapper([("/Users/old/work", "/Users/new/code"), ("/Users/old", "/Users/new")])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/Users/old/notes.txt", "/Users/new/notes.txt"),
        ("/Users/old/work/app/main.py", "/Users/new/code/app/main.py"),  # longest prefix wins
        ("/Users/old/work-tmp/x", "/Users/new/work-tmp/x"),  # "work" must end at a boundary
        ("/Users/old", "/Users/new"),
        ("/Users/oldest/x", "/Users/oldest/x"),  # never a partial component
        ("/Users/old.bak/x", "/Users/old.bak/x"),
        ("/mnt/Users/old/x", "/mnt/Users/old/x"),  # never mid-path
        ("cd /Users/old.", "cd /Users/new."),  # trailing punctuation is fine
        ("file:///Users/old/a", "file:///Users/new/a"),
        ("a=/Users/old/x:/Users/old/y", "a=/Users/new/x:/Users/new/y"),
    ],
)
def test_map_text_respects_path_boundaries(text: str, expected: str) -> None:
    assert MAPPER.map_text(text) == expected


def test_rewrites_are_single_pass() -> None:
    mapper = PathMapper([("/a", "/b"), ("/b", "/c")])
    assert mapper.map_text("/a/x /b/y") == "/b/x /c/y"


def test_map_json_rewrites_keys_and_values_without_mutating_input() -> None:
    original = {"/Users/old/f": ["/Users/old/g", 1, None], "flag": True}
    assert MAPPER.map_json(original) == {"/Users/new/f": ["/Users/new/g", 1, None], "flag": True}
    assert "/Users/old/f" in original


def test_rewrite_bytes_picks_strategy_by_suffix() -> None:
    jsonl = b'{"cwd":"/Users/old/a"}\nnot json /Users/old\n'
    assert MAPPER.rewrite_bytes(jsonl, ".jsonl") == b'{"cwd":"/Users/new/a"}\nnot json /Users/old\n'
    assert MAPPER.rewrite_bytes(b"see /Users/old/a", ".md") == b"see /Users/new/a"
    binary = b"\xff\xfe/Users/old"
    assert MAPPER.rewrite_bytes(binary, ".txt") == binary


def test_json_stays_valid_when_new_path_needs_escaping() -> None:
    mapper = PathMapper([("/Users/old", '/Users/we"ird\\name')])
    out = mapper.rewrite_bytes(b'{"p":"/Users/old/x"}', ".json")
    assert json.loads(out) == {"p": '/Users/we"ird\\name/x'}


def test_first_mapping_wins_for_duplicate_prefix_and_trailing_slash_is_ignored() -> None:
    mapper = PathMapper([("/Users/old/", "/Users/mine"), ("/Users/old", "/Users/auto")])
    assert mapper.map_text("/Users/old/a") == "/Users/mine/a"


def test_with_mapping_returns_new_mapper() -> None:
    extended = MAPPER.with_mapping("/Users/old/work", "/srv/work")
    assert extended.map_text("/Users/old/work/a") == "/srv/work/a"
    assert MAPPER.map_text("/Users/old/work/a") == "/Users/new/code/a"


@pytest.mark.parametrize("spec", ["no-separator", "relative=/x", "/x=relative", "/=/x", "/a/..=/x"])
def test_invalid_mappings_are_rejected(spec: str) -> None:
    with pytest.raises(RelayError):
        PathMapper([parse_mapping(spec)])


def test_jsonl_lines_split_on_newline_only() -> None:
    line = json.dumps({"p": "/Users/old/x y\u0085z"}, ensure_ascii=False)
    out = MAPPER.rewrite_bytes(f"{line}\r\n{line}".encode(), ".jsonl").decode()
    first, second = out.split("\n")
    assert first.endswith("\r")
    assert json.loads(first) == json.loads(second) == {"p": "/Users/new/x y\u0085z"}


def test_lone_surrogates_survive_as_json_escapes() -> None:
    out = MAPPER.rewrite_bytes(b'{"p":"/Users/old/x","e":"\\ud83d"}', ".jsonl")
    assert json.loads(out) == {"p": "/Users/new/x", "e": "\ud83d"}


def test_unchanged_json_is_byte_for_byte_identical() -> None:
    data = b'{ "a" : 1.0e-7, "e" : "\\ud83d", "s": "caf\\u00e9" }\n'
    assert MAPPER.rewrite_bytes(data, ".jsonl") == data
    assert MAPPER.rewrite_bytes(b"[" * 100_000, ".json") == b"[" * 100_000


def test_paths_after_escaped_newlines_are_rewritten() -> None:
    assert (
        MAPPER.map_text("out:\\n/Users/old/f\\t/Users/old/g")
        == "out:\\n/Users/new/f\\t/Users/new/g"
    )
