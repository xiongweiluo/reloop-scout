"""Load the editable JSON catalogue. Adding a product does not require a code change."""

from __future__ import annotations

import json
from pathlib import Path


class Catalog:
    def __init__(self, root: Path):
        self.root = root
        data = root / "data"
        self.products = _read(data / "products.json")
        self.parts = _read(data / "parts.json")
        self.cases = _read(data / "cases.json")
        self.stock_rows = _read(data / "stock.json")
        self.assumptions = _read(data / "assumptions.json")
        self.products_by_id = {row["article_id"]: row for row in self.products}
        self.stock_by_id = {row["part_id"]: row for row in self.stock_rows}

    @classmethod
    def load(cls, root: Path | None = None) -> "Catalog":
        if root is None:
            root = Path(__file__).resolve().parents[1]
        return cls(root)

    def internal_cases(self) -> list[dict]:
        return [row for row in self.cases if row.get("channel") == "internal_recovery"]

    def case(self, case_id: str) -> dict:
        for row in self.cases:
            if row["case_id"] == case_id:
                return row
        raise KeyError(case_id)

    def product(self, article_id: str) -> dict:
        try:
            return self.products_by_id[article_id]
        except KeyError as exc:
            raise KeyError(article_id) from exc

    def parts_for(self, article_id: str) -> list[dict]:
        return [row for row in self.parts if row["article_id"] == article_id]

    def search(self, query: str) -> list[dict]:
        words = [word for word in query.lower().split() if word]
        if not words:
            return list(self.products)
        found = []
        for product in self.products:
            haystack = " ".join(
                [
                    str(product.get("name") or ""),
                    str(product.get("variant") or ""),
                    str(product.get("article_id") or ""),
                    " ".join(product.get("keywords") or []),
                ]
            ).lower()
            if all(word in haystack for word in words):
                found.append(product)
        return found

    def case_for_article(self, article_id: str) -> dict | None:
        matches = [row for row in self.internal_cases() if row["article_id"] == article_id]
        return matches[0] if len(matches) == 1 else None


def _read(path: Path):
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)
