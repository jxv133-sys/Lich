"""The milestone brief: code map, handoff from the previous milestone, and
the files this milestone most likely needs, within budget."""

from lich import brief
from lich.contract import Contract


def rust_project(tmp_path):
    p = tmp_path / "todo"
    (p / "src").mkdir(parents=True)
    (p / "tests").mkdir()
    (p / "Cargo.toml").write_text('[package]\nname = "todo"\nversion = "0.1.0"\n')
    (p / "src/main.rs").write_text("mod store;\n\nfn main() {\n    store::run();\n}\n")
    (p / "src/store.rs").write_text(
        "pub struct Store {\n    items: Vec<String>,\n}\n\nimpl Store {\n"
        "    pub fn add(&mut self, title: &str) -> usize {\n        self.items.push(title.into());\n        self.items.len()\n    }\n}\n"
        "\npub fn run() {}\n")
    (p / "tests/cli.rs").write_text("#[test]\nfn test_add() {\n    assert!(true);\n}\n")
    (p / "target/debug").mkdir(parents=True)
    (p / "target/debug/junk.rs").write_text("fn hidden() {}\n")
    return p


def contract():
    return Contract.from_dict({"goal": "todo app", "milestones": [
        {"title": "Store tasks", "instructions": "Create src/store.rs", "check": "cargo build", "status": "done"},
        {"title": "Add command", "instructions": "Wire `add` into main.rs.",
         "check": "cargo test test_add 2>&1 | tee /dev/stderr | grep -q ok"}]})


def test_code_map_lists_signatures_with_line_numbers(tmp_path):
    p = rust_project(tmp_path)
    cmap = brief.code_map(p, 5000)
    assert "src/store.rs\n      1: pub struct Store" in cmap
    assert "6:   pub fn add(&mut self, title: &str) -> usize" in cmap
    assert "tests/cli.rs" in cmap and "fn test_add()" in cmap
    assert "junk" not in cmap                                       # build output left out
    small = brief.code_map(p, 60)
    assert len(small) < 200 and "more source files" in small or "not shown" in small


def test_brief_has_handoff_and_the_likely_files(tmp_path):
    p = rust_project(tmp_path)
    c = contract()
    log = [{"kind": "turn", "milestone": 1, "changed": ["src/store.rs", "Cargo.toml"], "check_passed": True,
            "check_output": "Finished dev profile"}]
    text = brief.build(p, c, c.milestones[1], log, budget_tokens=4000)
    assert "Previous milestone (1. Store tasks) finished." in text and "It changed: src/store.rs, Cargo.toml" in text
    assert "`cargo build` passed" in text and "Finished dev profile" in text
    files = text.split("most likely needs")[1]
    # main.rs is named in the instructions, tests/cli.rs holds the test the check runs,
    # store.rs was just changed, and Cargo.toml always helps.
    for f in ("`src/main.rs`", "`tests/cli.rs`", "`src/store.rs`", "`Cargo.toml`"):
        assert f in files, f
    assert "    6      pub fn add" in files                         # numbered like read_file
    assert len(text) <= 4000 * brief.CHARS_PER_TOKEN


def test_tight_budget_and_off(tmp_path):
    p = rust_project(tmp_path)
    c = contract()
    tiny = brief.build(p, c, c.milestones[1], [], budget_tokens=150)
    assert len(tiny) <= 150 * brief.CHARS_PER_TOKEN + 200        # files that don't fit are skipped
    assert brief.build(p, c, c.milestones[1], [], budget_tokens=0) == ""


def test_python_signatures(tmp_path):
    p = tmp_path / "py"; p.mkdir()
    (p / "app.py").write_text("class Store:\n    def add(self, title: str) -> int:\n        return 1\n\nasync def main():\n    pass\n")
    cmap = brief.code_map(p, 2000)
    assert "1: class Store" in cmap and "2:   def add(self, title: str) -> int" in cmap and "5: async def main()" in cmap
