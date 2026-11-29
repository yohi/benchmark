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


def git(repo,*args):
    return subprocess.run(["git","-C",str(repo),*args],check=True,capture_output=True,timeout=60).stdout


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
    if not revision or revision.startswith("-") or "\x00" in revision:
        raise ValueError("invalid Git revision")
    commit=git(repo,"rev-parse","--verify","--end-of-options",revision+"^{commit}").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}",commit):
        raise ValueError("unexpected commit ID")
    entries=git(repo,"ls-tree","-r","-z","-l",commit).split(b"\0")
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
        text=git(repo,"cat-file","blob",sha).decode("utf-8",errors="strict")
        result.extend(s for s in extract(path,text) if 20<=len(s.text)<=max_chars)
    return commit,result
