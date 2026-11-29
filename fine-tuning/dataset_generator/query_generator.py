"""Provider contract: local rules by default, no network or teacher model calls."""
import re
from typing import Protocol

class QueryProvider(Protocol):
    def queries(self, symbol): ...

class RuleProvider:
    def queries(self, symbol):
        words=re.sub(r"([a-z0-9])([A-Z])",r"\1 \2",symbol.name).replace("_"," ").strip()
        return [("en",f"Find the implementation of {words}"),
                ("ja",f"{words} の処理を実装しているコードを探す")]
