import os
import uuid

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


@pytest.mark.skipif(os.name != "nt", reason="the 260-character path limit is a Windows rule")
def test_keys_whose_full_path_exceeds_the_windows_260_limit_still_store_read_list_and_delete(tmp_path):
    """Regression: uploads failed with 'internal error' (FileNotFoundError) when the store sat in a deep folder, because organisation/environment/file ids
    (three UUIDs) plus the temp-file name pushed the path past 260 characters."""
    deep = tmp_path
    for part in ("a_rather_long_folder_name_one", "another_rather_long_folder_name_two"):
        deep = deep / part
    s = LocalArtifactStore(deep / "artifacts")
    key = "uploads/" + "/".join(str(uuid.uuid4()) for _ in range(3)) + "/synthetic_ap_invoices_2000.xlsx"
    assert len(str(s.root)) + len(key) + len("/.tmp-etsf1q1j") > 260  # the point of the test
    src = tmp_path / "in.bin"
    src.write_bytes(b"x" * 5000)
    assert s.put_file(key, str(src)).size == 5000 and s.exists(key) and s.get(key) == b"x" * 5000
    s.put(key.replace(".xlsx", ".txt"), b"small")
    assert sorted(i.path for i in s.list("uploads")) == sorted([key, key.replace(".xlsx", ".txt")])
    dest = tmp_path / "out.bin"
    s.get_file(key, str(dest))
    assert dest.read_bytes() == b"x" * 5000
    s.delete(key)
    assert not s.exists(key)
    assert not s.describe()["directory"].startswith("\\\\?\\")  # shown to people without the prefix
