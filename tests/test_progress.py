

def test_compiler_output_is_not_progress(tmp_path):
    from lich.progress import _iter_files, snapshot

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.c").write_text("int main(void){return 0;}")
    (tmp_path / "src" / "main.o").write_bytes(b"\x7fELF")
    (tmp_path / "app.exe").write_bytes(b"MZ")
    (tmp_path / "CMakeFiles").mkdir()
    (tmp_path / "CMakeFiles" / "x.txt").write_text("")
    (tmp_path / "cmake-build-debug").mkdir()
    (tmp_path / "cmake-build-debug" / "y.txt").write_text("")
    assert set(snapshot(tmp_path)) == {"src/main.c"}
    assert {p.name for p in _iter_files(tmp_path, build_output=True)} == {"main.c", "main.o", "app.exe"}


def test_vendored_libraries_are_one_entry_each(tmp_path):
    from lich.progress import _iter_files, changed_files, file_tree, snapshot

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.c").write_text("int main(void){return 0;}")
    lib = tmp_path / "third_party" / "sqlite"
    lib.mkdir(parents=True)
    (lib / "sqlite3.c").write_text("int sqlite3_open(void);")
    (lib / "sqlite3.h").write_text("")
    before = snapshot(tmp_path)
    assert set(before) == {"src/main.c", "third_party/sqlite/"}
    assert "third_party/sqlite/ (vendored library, 2 files)" in file_tree(tmp_path)
    (lib / "sqlite3ext.h").write_text("x")
    assert changed_files(before, snapshot(tmp_path)) == ["third_party/sqlite/"]   # still shows as progress
    assert {p.name for p in _iter_files(tmp_path)} == {"main.c"}
    assert {p.name for p in _iter_files(tmp_path / "third_party")} == {"sqlite3.c", "sqlite3.h", "sqlite3ext.h"}
