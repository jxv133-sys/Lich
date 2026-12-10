"""C projects: the brief, symbols, diagnostics, read_file's other argument names, and the header probe."""

import shutil
import subprocess
from pathlib import Path

import pytest

from lich import brief
from lich.contract import Contract
from lich.sandbox import Sandbox
from lich.tools import Tools, gcc_diagnostics
from test_sandbox import LocalWorkspace


@pytest.fixture
def cproj(tmp_path):
    p = tmp_path / "project"
    (p / "src").mkdir(parents=True)
    (p / "include").mkdir()
    (p / "tests").mkdir()
    (p / "Makefile").write_text("all:\n\tcc -Iinclude -o app src/fs.c src/main.c\n")
    (p / "include" / "fs.h").write_text("#include <stdio.h>\ntypedef struct Image {\n  int w;\n} Image;\nint fs_read(FILE *f);\n")
    (p / "src" / "fs.c").write_text('#include "fs.h"\n#include <jpeglib.h>\nint fs_read(FILE *f)\n{\n    return 0;\n}\n')
    (p / "src" / "main.c").write_text('#include "fs.h"\nint main(void) {\n    return fs_read(stdin);\n}\n')
    (p / "tests" / "test_fs.c").write_text("void test_read(void) {\n}\n")
    (p / ".lich").mkdir()
    (p / ".lich" / "contract.json").write_text("{}")
    return p


def tools(p):
    sb = Sandbox(LocalWorkspace(), p, str(p), watch=[], skip=[])
    sb.prepare([])
    return Tools(p, sb, mount_point="/workspace/project")


def test_brief_maps_c_and_preloads_source_with_header(cproj):
    m = brief.code_map(cproj, 5000)
    assert "include/fs.h" in m and "typedef struct Image" in m and "int fs_read(FILE *f)" in m
    c = Contract.from_dict({"goal": "g", "milestones": [
        {"title": "Read files", "instructions": "Finish fs.c.", "check": "make && ./run test_read"}]})
    files = brief.relevant_files(cproj, c.milestones[0], None)
    assert files[:2] == ["src/fs.c", "include/fs.h"] and "tests/test_fs.c" in files and "Makefile" in files


def test_symbols_finds_c_functions_and_types(cproj):
    out = tools(cproj).call("symbols", {"name": "fs_read"}).text
    assert "include/fs.h:5: int fs_read(FILE *f);" in out and "src/fs.c:3: int fs_read(FILE *f)" in out
    assert "src/main.c:3" in out.split("Used")[1]
    assert "include/fs.h:2" in tools(cproj).call("symbols", {"name": "Image"}).text


def test_read_file_takes_other_agents_argument_names(cproj):
    t = tools(cproj)
    out = t.call("read_file", {"path": "include/fs.h", "offset": 2, "limit": 2}).text
    assert out.splitlines()[0].strip().startswith("2") and "lines 2-3 of" in out
    assert "lines 4-5" in t.call("read_file", {"path": "include/fs.h", "start_line": 4, "end_line": 5}).text
    assert t.call("read_file", {"path": "include/fs.h", "colour": "red"}).error


def test_exit_141_is_explained(cproj):
    out = tools(cproj).call("run", {"command": "yes | head -1"}).text
    assert out.startswith("exit code 141") and "usually harmless" in out


def test_gcc_diagnostics_dedupes_and_hints_missing_headers():
    out = "\n".join([
        "src/fs.c:2:10: fatal error: jpeglib.h: No such file or directory",
        "    2 | #include <jpeglib.h>",
        "src/main.c:3:12: warning: unused variable 'x' [-Wunused-variable]",
        "src/main.c:3:12: warning: unused variable 'x' [-Wunused-variable]",
        "/usr/bin/ld: main.o: in function `main': undefined reference to `fs_open'",
        "make: *** [Makefile:2: all] Error 1"])
    text = gcc_diagnostics(out, 2, "make -k 2>&1")
    assert text.startswith("2 errors, 1 warning")
    assert "src/fs.c:2:10: fatal error: jpeglib.h" in text and "linker: undefined reference to `fs_open'" in text
    assert "apt-get install" in text
    assert gcc_diagnostics("", 0, "make").startswith("Builds cleanly")


def test_missing_headers_become_advice(cproj):
    assert brief.includes(cproj) == ["stdio.h", "jpeglib.h"]
    note = brief.missing_note("missing linux jpeglib.h\nmissing windows jpeglib.h\n")
    assert "apt-get install -y libjpeg-dev" in note and ".lich-setup.sh" in note and "stb_image" in note
    assert brief.missing_note("") == ""


@pytest.mark.skipif(not shutil.which("cc"), reason="no C compiler here")
def test_probe_script_runs(cproj):
    out = subprocess.run(["bash", "-c", brief.probe_script(["stdio.h", "surely_not_here_42.h"], windows=False)],
                         capture_output=True, text=True).stdout
    assert out.strip() == "missing linux surely_not_here_42.h"
