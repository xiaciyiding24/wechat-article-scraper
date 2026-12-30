"""Saved topic subscriptions: 公众号 + 关键词 + 回看天数.

A subscription is a reusable search recipe. ``check`` runs in the MCP layer:
it re-executes each recipe, filters through the scrape history, and only the
never-seen articles come back — so a daily check reports just the new stuff.

The store mirrors StateStore: one small JSON file (no binary artifacts),
atomically replaced on every write.
"""

import json
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .utils import get_logger, resolve_state_dir

logger = get_logger("subscriptions")

SCHEMA_VERSION = 1

MIN_DAYS, MAX_DAYS = 1, 365


def _as_list(value: Any) -> List[str]:
    """Accept a string (split on commas) or a list; strip empties."""
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, (list, tuple)):
        raise ValueError("accounts/keywords 需为字符串列表或逗号分隔字符串")
    items = [str(v).strip() for v in value if str(v).strip()]
    if len(items) != len(set(items)):
        raise ValueError("accounts/keywords 中有重复项")
    return items


class SubscriptionStore:
    """JSON-backed registry of topic subscriptions."""

    def __init__(self, path: Optional[str] = None):
        if path:
            self.path = Path(path)
        else:
            self.path = resolve_state_dir() / "subscriptions.json"
        self._data: Dict[str, Any] = self._load()

    # -- persistence (same shape as StateStore) --

    def _load(self) -> Dict[str, Any]:
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("subscriptions"), dict):
                    return data
                logger.warning(f"订阅文件格式不符，重新初始化: {self.path}")
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"订阅文件读取失败({e})，重新初始化")
        return {
            "schema": SCHEMA_VERSION,
            "created_at": datetime.now().isoformat(),
            "updated_at": None,
            "subscriptions": {},
        }

    def save(self) -> Path:
        """Write atomically so a crash never leaves a half-written file."""
        self._data["updated_at"] = datetime.now().isoformat()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".subs_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        return self.path

    # -- api --

    def add(
        self,
        name: str,
        accounts: Any = None,
        keywords: Any = None,
        days: Any = None,
    ) -> Dict[str, Any]:
        """Create or update one subscription. Returns the stored entry."""
        name = str(name or "").strip()
        if not name:
            raise ValueError("订阅名称不能为空")
        account_list = _as_list(accounts)
        keyword_list = _as_list(keywords)
        if not account_list and not keyword_list:
            raise ValueError("订阅至少需要 accounts 或 keywords 之一")
        if days is None:
            days = 7
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise ValueError(f"days 需为整数，收到: {days!r}")
        if not MIN_DAYS <= days <= MAX_DAYS:
            raise ValueError(f"days 需在 {MIN_DAYS}-{MAX_DAYS} 之间，收到: {days}")

        now = datetime.now().isoformat()
        registry = self._data["subscriptions"]
        entry = registry.get(name, {})
        created = entry.get("created_at", now)
        registry[name] = {
            "name": name,
            "accounts": account_list,
            "keywords": keyword_list,
            "days": days,
            "created_at": created,
            "last_checked": entry.get("last_checked"),
            "last_new_count": entry.get("last_new_count", 0),
            "check_count": entry.get("check_count", 0),
        }
        self.save()
        logger.info(f"订阅已保存: {name}（accounts={len(account_list)}, keywords={len(keyword_list)}）")
        return dict(registry[name])

    def remove(self, name: str) -> bool:
        """Drop one subscription. Returns True when it existed."""
        removed = self._data["subscriptions"].pop(str(name or "").strip(), None)
        if removed is not None:
            self.save()
        return removed is not None

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        entry = self._data["subscriptions"].get(str(name or "").strip())
        return dict(entry) if entry else None

    def list(self) -> List[Dict[str, Any]]:
        """All subscriptions, ordered by name."""
        return [dict(v) for _, v in sorted(self._data["subscriptions"].items())]

    def count(self) -> int:
        return len(self._data["subscriptions"])

    def mark_checked(self, name: str, new_count: int) -> None:
        """Record the outcome of one check run."""
        entry = self._data["subscriptions"].get(str(name or "").strip())
        if entry is None:
            return
        entry["last_checked"] = datetime.now().isoformat()
        entry["last_new_count"] = int(new_count)
        entry["check_count"] = entry.get("check_count", 0) + 1
        self.save()

    def clear(self) -> int:
        """Drop all subscriptions. Returns how many were removed."""
        removed = len(self._data["subscriptions"])
        self._data["subscriptions"] = {}
        self.save()
        return removed
