"""Resolve/download a public single-file safetensors encoder before training."""
import argparse
import json
import os
import re
import sys
from local_paths import new_output, model_directory

def main():
    p=argparse.ArgumentParser()
    p.add_argument("command",choices=["info","download"])
    p.add_argument("--model",required=True)
    p.add_argument("--revision")
    p.add_argument("--output")
    a=p.parse_args()
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT","15")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT","30")
    os.environ.setdefault("HF_HUB_DISABLE_XET","1")
    os.environ.setdefault("HF_HUB_DISABLE_IMPLICIT_TOKEN","1")
    from huggingface_hub import HfApi, snapshot_download
    if a.command=="info":
        info=HfApi().model_info(a.model,revision=a.revision,token=False,timeout=30)
        if not re.fullmatch(r"[0-9a-f]{40}",info.sha or ""):
            raise ValueError("missing immutable model revision")
        card=info.card_data
        print(json.dumps({"model":a.model,"revision":info.sha,
                          "license":getattr(card,"license",None),
                          "files":[s.rfilename for s in info.siblings or []]}))
        return
    if not a.output or not re.fullmatch(r"[0-9a-f]{40}",a.revision or ""):
        p.error("download requires output and full revision")
    out=new_output(a.output)
    out.mkdir(parents=True, exist_ok=False)
    print("[download] fetching config, tokenizer and model.safetensors",file=sys.stderr,flush=True)
    snapshot_download(repo_id=a.model,revision=a.revision,local_dir=out,token=False,
                      allow_patterns=["config.json","model.safetensors","tokenizer.json",
                                      "tokenizer_config.json","vocab.txt","special_tokens_map.json",
                                      "added_tokens.json","README.md"],
                      max_workers=2,etag_timeout=15)
    model_directory(out)
    for name in ("config.json","model.safetensors"):
        if not (out/name).is_file() or (out/name).stat().st_size==0:
            raise ValueError(f"missing {name}")
    if not any((out/n).is_file() for n in ("tokenizer.json","vocab.txt")):
        raise ValueError("missing tokenizer")
    print(f"[download] complete: {(out/'model.safetensors').stat().st_size} bytes",file=sys.stderr,flush=True)

if __name__=="__main__":
    main()
