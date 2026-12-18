import os

import pytest

from udi.artifacts import ArtifactError, LocalArtifactStore, clean_path, sha256


def test_put_get_list_delete_and_atomic_overwrite(tmp_path):
    s = LocalArtifactStore(tmp_path)
    s.put("runs/r1/t/a.csv", b"1")
    s.put("runs/r1/t/b.json", b"{}")
    s.put("runs/r1/t/a.csv", b"22")  # overwrite replaces whole file
    assert s.get("runs/r1/t/a.csv") == b"22" and s.exists("runs/r1/t/b.json")
    assert [(a.path, a.size) for a in s.list("runs/r1")] == [("runs/r1/t/a.csv", 2), ("runs/r1/t/b.json", 2)]
    assert s.list("runs/none") == [] and not any(n.startswith(".tmp-") for _, _, fs in os.walk(tmp_path) for n in fs)
    s.delete("runs/r1/t/a.csv"); s.delete("runs/r1/t/a.csv")
    assert not s.exists("runs/r1/t/a.csv")
    s.delete_prefix("runs/r1")
    assert s.list("runs") == []
    assert sha256(b"abc").startswith("ba7816bf")


@pytest.mark.parametrize("bad", ["../x", "a/../../b", "/etc/passwd", "C:/x", "a/./b", "", "a b/c", "a/b;c", "..", "a\\..\\b"])
def test_paths_are_validated_so_nothing_escapes_the_root(tmp_path, bad):
    s = LocalArtifactStore(tmp_path / "root")
    with pytest.raises(ArtifactError):
        s.put(bad, b"x")
    with pytest.raises(ArtifactError):
        s.get(bad)
    assert not (tmp_path / "x").exists() and clean_path("a/b/c.txt") == "a/b/c.txt"


def test_missing_artifact_is_a_clear_error(tmp_path):
    with pytest.raises(ArtifactError, match="not found"):
        LocalArtifactStore(tmp_path).get("nope/x.csv")


def test_reading_a_directory_is_a_clean_not_found_never_an_os_error(tmp_path):
    s = LocalArtifactStore(tmp_path)
    s.put("runs/r1/t/a.txt", b"x")
    for d in ("runs", "runs/r1", "runs/r1/t"):
        with pytest.raises(ArtifactError, match="not found"):
            s.get(d)
        assert s.exists(d) is False
