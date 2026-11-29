"""Read only tracked blobs from an explicit Git commit. No working-tree reads."""
import ast
import re
import subprocess
from dataclasses import dataclass
from local_paths import existing_directory

@dataclass(frozen=True)
class Symbol:
    path: str
    name: str
    text: str


def valid_revision(value):
    if (not isinstance(value, str) or not value or value.startswith("-")
            or any(ord(char) <= 32 or ord(char) == 127 for char in value)):
        return False
    match = re.fullmatch(r"([^~^]+)((?:[~^][0-9]*)*)", value)
    if not match:
        return False
    base, suffix = match.groups()
    if (not base or base == "@" or base.startswith("/") or base.endswith(("/", "."))
            or ".." in base or "//" in base or "@{" in base
            or any(char in base for char in "~^:?*[\\")
            or any(part.startswith(".") or part.endswith(".") or part.lower().endswith(".lock")
                   for part in base.split("/"))):
        return False
    return True


def git(repo, operation, value):
    if operation == "resolve":
        if not valid_revision(value):
            raise ValueError("invalid Git revision")
        args = ["cat-file", "--batch-check=%(objectname) %(objecttype)"]
        git_input = (value + "^{commit}\n").encode("utf-8")
    elif operation == "tree":
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ValueError("invalid Git commit ID")
        args = ["ls-tree", "-r", "-z", "-l", value]
        git_input = None
    elif operation == "blob":
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}", value):
            raise ValueError("invalid Git blob ID")
        args = ["cat-file", "blob", value]
        git_input = None
    else:
        raise ValueError("unsupported Git operation")
    result = subprocess.run(
        ["git", *args],
        input=git_input,
        cwd=repo,
        check=True,
        capture_output=True,
        timeout=60,
        shell=False,
    ).stdout
    if operation == "resolve":
        match = re.fullmatch(rb"([0-9a-f]{40}) commit\n", result)
        if not match:
            raise ValueError("revision did not resolve to a commit")
        return match.group(1) + b"\n"
    return result


def extract(path, text):
    if path.endswith(".py"):
        try:
            tree=ast.parse(text)
        except SyntaxError:
            return []
        return [Symbol(path,n.name,ast.get_source_segment(text,n) or "")
                for n in ast.walk(tree) if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef))]
    from tree_sitter import Language, Parser
    if path.endswith((".ts",".tsx")):
        import tree_sitter_typescript as lang
        language=Language(lang.language_tsx() if path.endswith(".tsx") else lang.language_typescript())
    else:
        import tree_sitter_javascript as lang
        language=Language(lang.language())
    raw=text.encode("utf-8")
    parser=Parser(language)
    root=parser.parse(raw).root_node
    if root.has_error:
        return []
    result=[]
    stack=[root]
    while stack:
        node=stack.pop()
        name=node.child_by_field_name("name")
        if node.type in {"function_declaration","class_declaration","method_definition","generator_function_declaration"} and name:
            result.append(Symbol(path,name.text.decode("utf-8"),node.text.decode("utf-8")))
        if node.type=="variable_declarator" and name:
            value=node.child_by_field_name("value")
            if value and value.type in {"arrow_function","function_expression"}:
                result.append(Symbol(path,name.text.decode("utf-8"),node.text.decode("utf-8")))
        stack.extend(reversed(node.named_children))
    return result


def collect(repo, revision, prefixes, max_files, max_chars):
    repo=existing_directory(repo)
    commit=git(repo,"resolve",revision).decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}",commit):
        raise ValueError("unexpected commit ID")
    entries=git(repo,"tree",commit).split(b"\0")
    result=[]
    selected=0
    for entry in entries:
        if not entry: continue
        meta, raw_path=entry.split(b"\t",1)
        mode,kind,sha,size=meta.decode().split()
        path=raw_path.decode("utf-8")
        if kind!="blob" or mode not in {"100644","100755"} or int(size)>256*1024:
            continue
        if not path.endswith((".py",".ts",".tsx",".js",".jsx",".mjs",".cjs")) or not any(
            path==p or path.startswith(p.rstrip("/")+"/") for p in prefixes):
            continue
        if any(part.startswith(".") or part in {"node_modules","vendor","dist","build","fixtures"} for part in path.split("/")):
            continue
        selected+=1
        if selected>max_files: break
        text=git(repo,"blob",sha).decode("utf-8",errors="strict")
        result.extend(s for s in extract(path,text) if 20<=len(s.text)<=max_chars)
    return commit,result
