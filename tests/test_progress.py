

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
