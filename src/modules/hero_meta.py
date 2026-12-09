"""守望先锋英雄元数据注册表：位置（重装/输出/支援）与判区口径的权威来源。

用途：给模型上下文注入确定性位置标签，避免大模型按过期记忆把英雄位置判错
（重做改位、新英雄、国服译名等情况）。「是区吗」与单局「AI 锐评」共用本模块。

数据来源优先级（双层兜底）：
1. ``res/hero_meta.json`` —— 主表，含中文位置、别名、判区口径 ``eval_hint``；
2. ``res/query_tool.json`` 的 ``heroList[].roleType`` —— 主表未收录时按中文名兜底，
   只给位置、不给口径，并打 WARNING 提醒补表；
3. 两边都查不到 —— ``[位置:未知，严禁猜测]``。
"""
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable

logger = logging.getLogger("overstats.hero_meta")

_COMPACT_RE = re.compile(r"[\s:._\-·'’/]+")


@dataclass(frozen=True)
class ResolvedHero:
    raw_name: str
    standard_name: str
    role: str
    eval_hint: str
    is_known: bool
    # meta = 主表命中；query_tool = 用上游 roleType 兜底；unknown = 都查不到
    source: str = "meta"

    def to_prompt_tag(self, include_hint: bool = True) -> str:
        """生成强注入到大模型上下文里的确定性标签。"""
        if not self.is_known:
            return "[位置:未知，严禁猜测]"
        if include_hint and self.eval_hint:
            return f"[位置:{self.role} | 口径:{self.eval_hint}]"
        return f"[位置:{self.role}]"


class HeroMetaRegistry:
    """守望先锋英雄元数据注册表：负责归一化匹配与战绩上下文预注入。"""

    def __init__(
        self,
        json_path: str | Path,
        *,
        fallback_roles: dict[str, str] | None = None,
    ) -> None:
        self.json_path = Path(json_path)
        self._exact_index: dict[str, dict[str, Any]] = {}
        self._compact_index: dict[str, dict[str, Any]] = {}
        self._warned_unknowns: set[str] = set()
        self._warned_fallbacks: set[str] = set()
        self.version: str = "unknown"
        # 双层兜底：上游 query_tool.json 的 heroList 名称 → 中文位置
        self._fb_exact: dict[str, str] = {}
        self._fb_compact: dict[str, str] = {}
        for raw_key, role in (fallback_roles or {}).items():
            if not isinstance(raw_key, str) or not raw_key.strip() or not role:
                continue
            self._fb_exact.setdefault(self._normalize_exact(raw_key), str(role))
            self._fb_compact.setdefault(self._normalize_compact(raw_key), str(role))
        self.reload()

    @staticmethod
    def _normalize_exact(name: str) -> str:
        # NFKC 会把全角冒号“：”、全角空格、全角字母数字统一转成半角
        return unicodedata.normalize("NFKC", name).strip().lower()

    @classmethod
    def _normalize_compact(cls, name: str) -> str:
        return _COMPACT_RE.sub("", cls._normalize_exact(name))

    def reload(self) -> None:
        """读取或热重载 hero_meta.json。"""
        self._exact_index.clear()
        self._compact_index.clear()
        self._warned_unknowns.clear()
        self._warned_fallbacks.clear()

        if not self.json_path.exists():
            logger.error(
                "[overstats] 未找到英雄元数据文件: %s，将仅用 query_tool 位置兜底",
                self.json_path,
            )
            return

        try:
            data = json.loads(self.json_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error(
                "[overstats] 解析英雄元数据文件失败 (%s): %s，将仅用 query_tool 位置兜底",
                self.json_path,
                exc,
            )
            return

        self.version = str(data.get("version", "unknown"))
        heroes = data.get("heroes", [])

        for hero in heroes:
            candidates = [
                hero.get("id", ""),
                hero.get("standard_name", ""),
                *(hero.get("aliases") or []),
            ]
            for raw_key in candidates:
                if not isinstance(raw_key, str) or not raw_key.strip():
                    continue

                exact_key = self._normalize_exact(raw_key)
                compact_key = self._normalize_compact(raw_key)

                if exact_key in self._exact_index and self._exact_index[exact_key] is not hero:
                    logger.warning(
                        "[overstats] 英雄别名冲突 '%s'：%s vs %s",
                        raw_key,
                        self._exact_index[exact_key].get("standard_name"),
                        hero.get("standard_name"),
                    )
                self._exact_index[exact_key] = hero

                # 去符号兜底表仅在无冲突时写入，避免极端简写误撞
                if compact_key and compact_key not in self._compact_index:
                    self._compact_index[compact_key] = hero

        logger.info(
            "[overstats] 已加载英雄元数据版本 %s，共 %d 位英雄（query_tool 兜底 %d 条）",
            self.version,
            len(heroes),
            len(self._fb_exact),
        )

    def resolve(self, raw_name: Any) -> ResolvedHero:
        """按原始英雄名做归一化匹配；主表未收录时用 query_tool 位置兜底。"""
        raw_str = "" if raw_name is None else str(raw_name).strip()
        if not raw_str:
            logger.warning("[overstats] 收到空的英雄名称字段，已使用未知兜底")
            return ResolvedHero(
                raw_name="",
                standard_name="未知英雄",
                role="未知",
                eval_hint="",
                is_known=False,
                source="unknown",
            )

        exact_key = self._normalize_exact(raw_str)
        hero = self._exact_index.get(exact_key)
        if hero is None:
            compact_key = self._normalize_compact(raw_str)
            hero = self._compact_index.get(compact_key)

        if hero is not None:
            return ResolvedHero(
                raw_name=raw_str,
                standard_name=str(hero["standard_name"]),
                role=str(hero["role"]),
                eval_hint=str(hero.get("eval_hint", "")),
                is_known=True,
                source="meta",
            )

        # ── 第二层兜底：query_tool.json 的 roleType（只给位置，无口径）──
        compact_key = self._normalize_compact(raw_str)
        fb_role = self._fb_exact.get(exact_key) or self._fb_compact.get(compact_key)
        if fb_role:
            if exact_key not in self._warned_fallbacks:
                self._warned_fallbacks.add(exact_key)
                logger.warning(
                    "[overstats] 英雄 '%s' 未收录于 %s，已用 query_tool roleType 兜底为「%s」（无判区口径），请补充英雄表",
                    raw_str,
                    self.json_path.name,
                    fb_role,
                )
            return ResolvedHero(
                raw_name=raw_str,
                standard_name=raw_str,
                role=fb_role,
                eval_hint="",
                is_known=True,
                source="query_tool",
            )

        # 同一个未知英雄在本次进程内只打一次明显告警，防止刷爆日志
        if exact_key not in self._warned_unknowns:
            self._warned_unknowns.add(exact_key)
            logger.warning(
                "[overstats] 匹配不到英雄 '%s'，已标记为未知并禁止模型猜测，请及时补充到 %s",
                raw_str,
                self.json_path.name,
            )
        return ResolvedHero(
            raw_name=raw_str,
            standard_name=raw_str,
            role="未知",
            eval_hint="",
            is_known=False,
            source="unknown",
        )

    def role_label(self, hero_name: Any) -> str:
        """只取位置标签（用于图片渲染，不含口径）。未知返回空串。"""
        resolved = self.resolve(hero_name)
        return resolved.role if resolved.is_known else ""

    def enrich_records(
        self,
        records: Iterable[dict[str, Any]],
        hero_field: str = "hero",
        include_hint: bool = True,
    ) -> list[dict[str, Any]]:
        """
        给结构化战绩列表注入标准字段（不改动原 dict）。
        图片渲染模板可直接读取 hero_role / hero_standard_name，不用从大模型文本里抠。

        ``hero`` 字段可能是「温斯顿/查莉娅」这类多英雄拼接串，此时按 `/` 拆分逐个查表，
        并额外产出：
        - ``hero_role``: 去重后的位置（出现顺序）拼接，如「重装」「重装/支援」
        - ``hero_roles``: 逐英雄位置列表（与拆分顺序一一对应）
        """
        enriched: list[dict[str, Any]] = []
        for item in records:
            raw = item.get(hero_field)
            raw_str = "" if raw is None else str(raw)
            parts = [p.strip() for p in raw_str.split("/") if p.strip()]
            if not parts:
                parts = [raw_str.strip()]

            resolved_list = [self.resolve(p) for p in parts]
            roles_in_order: list[str] = []
            for r in resolved_list:
                if r.is_known and r.role not in roles_in_order:
                    roles_in_order.append(r.role)

            if len(resolved_list) == 1:
                resolved = resolved_list[0]
                standard_name = resolved.standard_name
                eval_hint = resolved.eval_hint
                llm_tag = resolved.to_prompt_tag(include_hint=include_hint)
                is_known = resolved.is_known
            else:
                # 多英雄：口径逐项拼接（仅主角会用到），位置去重后展示
                standard_name = "/".join(r.standard_name for r in resolved_list)
                hints = [f"{r.standard_name}:{r.eval_hint}" for r in resolved_list if r.eval_hint]
                eval_hint = "；".join(hints)
                llm_tag = " ".join(r.to_prompt_tag(include_hint=include_hint) for r in resolved_list)
                is_known = any(r.is_known for r in resolved_list)

            new_item = dict(item)
            new_item["hero_standard_name"] = standard_name
            new_item["hero_role"] = "/".join(roles_in_order)
            new_item["hero_roles"] = roles_in_order
            new_item["hero_eval_hint"] = eval_hint
            new_item["hero_known"] = is_known
            new_item["hero_llm_tag"] = llm_tag
            enriched.append(new_item)
        return enriched

    def build_llm_context(
        self,
        records: Iterable[dict[str, Any]],
        hero_field: str = "hero",
        include_hint: bool = True,
        exclude_keys: set[str] | None = None,
    ) -> str:
        """
        直接把战绩列表格式化成带强定位标注的文本块，喂给“是区吗”的大模型上下文。
        """
        skip = set(exclude_keys or set())
        skip.update(
            {
                hero_field,
                "hero_standard_name",
                "hero_role",
                "hero_roles",
                "hero_eval_hint",
                "hero_known",
                "hero_llm_tag",
            }
        )

        lines: list[str] = []
        for item in records:
            resolved = self.resolve(item.get(hero_field))
            tag = resolved.to_prompt_tag(include_hint=include_hint)
            metrics = "，".join(
                f"{k}:{v}" for k, v in item.items() if k not in skip and v is not None
            )
            if metrics:
                lines.append(f"- {resolved.standard_name} {tag}：{metrics}")
            else:
                lines.append(f"- {resolved.standard_name} {tag}")
        return "\n".join(lines)


# ── 模块级单例 + query_tool 兜底表（「是区吗」与「AI 锐评」共用，避免各自读盘）──

_QT_ROLE_CN = {"tank": "重装", "dps": "输出", "healer": "支援"}
_HERO_META: "HeroMetaRegistry | None" = None


def _resource_dir() -> Path:
    """与其它模块一致：优先用 font_resolver 的统一资源目录解析。"""
    try:
        from .font_resolver import resolve_resource_dir

        return resolve_resource_dir()
    except Exception:  # pragma: no cover - 极端情况下回退到相对路径
        return Path(__file__).resolve().parents[2] / "res"


def query_tool_fallback_roles() -> Dict[str, str]:
    """用 res/query_tool.json 的 heroList.name → 中文位置，作为 hero_meta.json 未收录时的兜底。"""
    path = _resource_dir() / "query_tool.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    roles: Dict[str, str] = {}
    for item in data.get("heroList", []) or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        role_cn = _QT_ROLE_CN.get(str(item.get("roleType") or "").strip().lower())
        if name and role_cn:
            roles.setdefault(name, role_cn)
    return roles


def get_hero_meta() -> "HeroMetaRegistry":
    """模块级单例：首次调用读盘一次，之后全程复用（「是区吗」与「AI 锐评」共享同一实例）。"""
    global _HERO_META
    if _HERO_META is None:
        try:
            _HERO_META = HeroMetaRegistry(
                _resource_dir() / "hero_meta.json",
                fallback_roles=query_tool_fallback_roles(),
            )
        except Exception as exc:  # 文件缺失/损坏都不阻断主流程，降级为未知兜底
            logger.warning("[overstats] 英雄元数据加载失败，降级为未知兜底：%s", exc)
            _HERO_META = HeroMetaRegistry(Path("/nonexistent/hero_meta.json"))
    return _HERO_META


if __name__ == "__main__":
    # 本地自测：python -m src.modules.hero_meta（在后端根目录执行）
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")

    reg = get_hero_meta()
    for name in ("温斯顿", "D.Va", "骇灾", "天使", "未来第56号新英雄"):
        r = reg.resolve(name)
        print(f"{name:10} -> {r.to_prompt_tag()[:50]}  source={r.source}")

