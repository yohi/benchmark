"""Weakly labeled, group-disjoint code-search dataset. Explicit local output."""
import argparse
import hashlib
import json
import random
import re
from collections import Counter,defaultdict
from pathlib import Path
from .extractor import collect
from .query_generator import RuleProvider
from lab import validate


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def normalized(text):
    return re.sub(r"\s+","",text)


def tokens(text):
    return set(re.findall(r"[a-z0-9]+",re.sub(r"([a-z0-9])([A-Z])",r"\1 \2",text).lower()))


def make_splits(symbols, seed, candidates, provider=None, max_symbols=200):
    provider=provider or RuleProvider()
    # Remove identical code across the entire corpus; exclude ambiguous names as positives.
    hashes=Counter(digest(normalized(s.text)) for s in symbols)
    clean=[s for s in symbols if hashes[digest(normalized(s.text))]==1]
    by_file=defaultdict(list)
    for s in clean: by_file[s.path].append(s)
    paths=sorted(by_file)
    if len(paths)<5: raise ValueError("need at least five distinct source files")
    random.Random(seed).shuffle(paths)
    n=max(1,len(paths)//5)
    groups={"train":paths[2*n:],"dev":paths[:n],"test":paths[n:2*n]}
    output={}
    for split, files in groups.items():
        pool=[s for path in files for s in by_file[path]]
        names=Counter(s.name.casefold() for s in pool)
        rows=[]
        norm={s:normalized(s.text) for s in pool}
        name_tokens={s:tokens(s.name) for s in pool}
        fingerprints={s:digest(s.text) for s in pool}
        positives=list(pool)
        random.Random(f"{seed}:{split}").shuffle(positives)
        chosen_symbols=0
        for s in positives:
            if chosen_symbols>=max_symbols: break
            if names[s.name.casefold()]!=1: continue
            words=name_tokens[s]
            negatives=[v for v in pool if v.name.casefold()!=s.name.casefold()
                       and norm[v] not in norm[s] and norm[s] not in norm[v]]
            negatives.sort(key=lambda v:(-len(words & name_tokens[v]),v.path,v.name,fingerprints[v]))
            if len(negatives)<candidates-1: continue
            chosen_symbols+=1
            for language,query in provider.queries(s):
                group=digest(s.path+"\0"+s.name+"\0"+language+"\0"+digest(s.text))
                chosen=[(s,"relevant")]+[(v,"irrelevant") for v in negatives[:candidates-1]]
                random.Random(group+str(seed)).shuffle(chosen)
                for v,label in chosen:
                    rows.append({"id":digest(group+"\0"+digest(v.text)), "group":group,
                                 "input":{"query":query,"candidate":v.text}, "label":label,
                                 "provenance":{"query_path":s.path,"candidate_path":v.path,
                                               "symbol":v.name,"language":language,"label_kind":"WEAK_RULE"}})
        if not rows: raise ValueError(f"insufficient candidate groups in {split}; broaden allowed paths or reduce candidates")
        output[split]=rows
    # The same name-derived query may occur across files; reject cross-split query overlap.
    seen=set()
    for split in output:
        queries={r["input"]["query"] for r in output[split]}
        overlap=seen & queries
        if overlap:
            output[split]=[r for r in output[split] if r["input"]["query"] not in overlap]
        seen.update(queries)
        if not output[split]: raise ValueError(f"no distinct queries in {split}")
    return output


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--repo",required=True)
    p.add_argument("--revision",default="HEAD")
    p.add_argument("--include",action="append",required=True,help="approved tracked path prefix")
    p.add_argument("--output",required=True)
    p.add_argument("--candidates",type=int,default=10)
    p.add_argument("--max-files",type=int,default=500)
    p.add_argument("--max-symbols-per-split",type=int,default=200,help="positive symbols per split before bilingual expansion")
    p.add_argument("--max-chars",type=int,default=4000)
    p.add_argument("--seed",type=int,default=42)
    a=p.parse_args()
    if not 2<=a.candidates<=50 or not 1<=a.max_files<=5000 or not 20<=a.max_chars<=20000 or not 1<=a.max_symbols_per_split<=2000:
        p.error("invalid bounds")
    if any(not x or x in {".","/"} or x.startswith("/") or ".." in x.split("/") for x in a.include):
        p.error("explicit relative path prefixes required")
    out=Path(a.output)
    if out.exists(): p.error("output already exists")
    commit,symbols=collect(a.repo,a.revision,a.include,a.max_files,a.max_chars)
    splits=make_splits(symbols,a.seed,a.candidates,max_symbols=a.max_symbols_per_split)
    out.mkdir(parents=True,exist_ok=False)
    paths=[]
    for split, rows in splits.items():
        path=out/f"{split}.jsonl"
        path.write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),encoding="utf-8")
        paths.append(path)
    evidence=validate(paths)
    manifest={"status":"WEAK_LABELS_NOT_APPROVED","source_commit":commit,"include":a.include,
              "seed":a.seed,"candidates":a.candidates,"max_symbols_per_split":a.max_symbols_per_split,"counts":{k:len(v) for k,v in splits.items()},
              "groups":{k:len({r["group"] for r in v}) for k,v in splits.items()},
              "sha256":dict(zip(splits,evidence["sha256"])),
              "warning":"Name-derived queries and heuristic negatives; manually inspect labels. No proof of semantic independence or real retrieval quality."}
    (out/"dataset-manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    print(json.dumps(manifest,indent=2))


if __name__=="__main__":
    main()
