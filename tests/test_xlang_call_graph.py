import os

import pytest

from scripts.xlang_call_graph import (
    build_index,
    callers_of,
    changed_definitions,
    family_of,
    scan_source,
)


def _names(defs):
    return [name for _, name in defs]


# --- family_of ---

@pytest.mark.parametrize("path,family", [
    ("a/b.ts", "js"), ("x.JS", "js"), ("main.go", "go"), ("A.java", "java"),
    ("Svc.cs", "java"), ("m.rb", "ruby"), ("i.php", "php"), ("x.py", None), ("Dockerfile", None),
])
def test_family_of(path, family):
    assert family_of(path) == family


# --- definitions per language ---

def test_js_definitions():
    src = """
export async function loadUser(id) {
const parse = (s) => s.trim();
let handler = async function () {}
export const fetchAll = async (url): Promise<void> => {}
class Svc {
  async save(item) {
  if (x) {
  constructor(a) {
}
"""
    defs, _ = scan_source("js", src)
    assert _names(defs) == ["loadUser", "parse", "handler", "fetchAll", "save"]


def test_go_definitions():
    src = "func Start(cfg Config) error {\nfunc (s *Server) handle(w http.ResponseWriter) {\nfunc Map[T any](xs []T) {\n"
    assert _names(scan_source("go", src)[0]) == ["Start", "handle", "Map"]


def test_java_definitions_exclude_control_flow_and_calls():
    src = """
public class A {
  public static void main(String[] args) {
  private List<String> names(int n)
  } else if (x) {
  return compute(a);
  foo(a,
  public async Task<int> RunAsync(CancellationToken t) {
"""
    assert _names(scan_source("java", src)[0]) == ["main", "names", "RunAsync"]


def test_ruby_and_php_definitions():
    assert _names(scan_source("ruby", "def self.build\n  def valid?\n")[0]) == ["build", "valid?"]
    assert _names(scan_source("php", "public static function make($x) {\nfunction &ref() {\n")[0]) == ["make", "ref"]


# --- calls ---

def test_calls_skip_keywords_comments_and_own_definition():
    src = "function a() {\n  if (b()) { return c.d(1); }\n  // e()\n}\n"
    _, calls = scan_source("js", src)
    assert sorted(name for _, name in calls) == ["b", "d"]


def test_ruby_receiver_calls_without_parens():
    _, calls = scan_source("ruby", "def run\n  user.save!\nend\n")
    assert ("save!" in [n for _, n in calls])


# --- index + callers ---

@pytest.fixture
def repo(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "util.ts").write_text("export function helper(x) {\n  return x;\n}\n")
    (tmp_path / "src" / "app.js").write_text(
        "helper(0);\nfunction main() {\n  helper(1);\n}\nfunction other() {\n  helper(2);\n}\n")
    (tmp_path / "svc.go").write_text("func helper() {\n}\n")  # different family
    (tmp_path / "caller.go").write_text("func run() {\n  helper()\n}\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "dep.js").write_text("function x() {\n  helper();\n}\n")
    (tmp_path / "big.js").write_text("helper();\n" * 60000)  # over MAX_FILE_BYTES
    return str(tmp_path)


def test_callers_within_language_family_only(repo):
    index = build_index(repo)
    assert callers_of(index, "src/util.ts", "helper") == ["src/app.js:1", "src/app.js:main", "src/app.js:other"]
    assert callers_of(index, "svc.go", "helper") == ["caller.go:run"]


def test_index_skips_vendor_dirs_and_large_files(repo):
    index = build_index(repo)
    assert not any(p.startswith("node_modules/") for p in index["defs"])
    assert "big.js" not in index["defs"]


def test_index_skips_symlinks_and_undecodable(tmp_path):
    (tmp_path / "bin.js").write_bytes(b"\xff\xfe\x00bad")
    target = tmp_path / "real.js"
    target.write_text("function f() {\n}\n")
    os.symlink(target, tmp_path / "link.js")
    index = build_index(str(tmp_path))
    assert set(index["defs"]) == {"real.js"}


def test_recursion_is_not_reported_as_a_caller(tmp_path):
    (tmp_path / "r.js").write_text("function fact(n) {\n  return n * fact(n - 1);\n}\n")
    index = build_index(str(tmp_path))
    assert callers_of(index, "r.js", "fact") == []


def test_changed_definitions_respects_hunk_ranges(repo):
    index = build_index(repo)
    assert changed_definitions(index, "src/app.js", [(5, 7)]) == ["other"]
    assert changed_definitions(index, "src/app.js", []) == ["main", "other"]
    assert changed_definitions(index, "missing.js", [(1, 9)]) == []


def test_js_property_and_object_literal_definitions():
    src = "res.send = function send(body) {\nexports.load = async (x) => {\nconst api = {\n  fetch: function (u) {\n  save: async (i) => {\n"
    assert _names(scan_source("js", src)[0]) == ["send", "load", "fetch", "save"]


def test_js_call_with_callback_is_not_a_definition():
    src = "function outer() {\n  sendfile(res, file, opts, function (err) {\n  describe('x', () => {\n"
    defs, calls = scan_source("js", src)
    assert _names(defs) == ["outer"]
    assert "sendfile" in [n for _, n in calls]


def test_star_lines_are_comments_only_in_block_comment_style():
    src = "/**\n * helper(x) in a doc comment\n */\nclass A {\n  *items() {\n    yield total\n      *scale(2);\n  }\n}\n"
    defs, calls = scan_source("js", src)
    assert _names(defs) == ["items"]
    names = [n for _, n in calls]
    assert "scale" in names and "helper" not in names
