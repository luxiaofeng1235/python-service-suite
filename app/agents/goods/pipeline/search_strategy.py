"""
============================================
商品搜索策略 - 组合查询结果管理
============================================
按查询任务保存候选，局部更新价格筛选和详情复查结果。
"""

from dataclasses import dataclass, field

from app.agents.goods.pipeline.facts import FactsFormatter
from app.agents.goods.pipeline.planner import PRICE_TOOL_NAME, PRODUCT_TOOL_NAME
from app.agents.runtime import AgentStep
from app.schemas.agent.goods_data import ProductDTO


@dataclass
class SearchGroup:
    """同一购买需求的备选商品和本次查询提示。"""

    label: str
    products: list[ProductDTO]
    notice: str = ""
    source_ids: set[int] = field(init=False)

    def __post_init__(self) -> None:
        """保留原始候选范围，让调整价格和失败重试能定位到同一组。"""
        self.source_ids = {item.product_id for item in self.products}


class SearchStrategy:
    """每轮单独收集商品，计划使用稳定的步骤 ID，直接查询按搜索范围归组。"""

    def __init__(self) -> None:
        self.groups: dict[str, SearchGroup] = {}

    @staticmethod
    def is_refinement(previous_query: str, current_query: str) -> bool:
        """匹配相同品类及前置修饰词，避免游戏 CPU 和游戏显卡互相覆盖。"""
        previous = "".join(previous_query.casefold().split())
        current = "".join(current_query.casefold().split())
        return bool(previous and current and (previous.endswith(current) or current.endswith(previous)))

    def apply(self, step: AgentStep, *, scope: str | None = None) -> None:
        """计划步骤局部替换，常规查询通过校验后的工具参数定位受影响的范围。"""
        result = FactsFormatter.read_result(step.message) if step.success else None
        products = FactsFormatter.read_products(result) if result else []
        args = step.tool_arguments
        notice = ""
        if not products:
            if result is None or result.get("found") is True:
                notice = "商品查询失败，请稍后重试。"
            else:
                notice = FactsFormatter.fallback([result])

        if step.tool_name == PRODUCT_TOOL_NAME:
            product_id = args.get("product_id")
            label = f"商品 ID {product_id}" if product_id else "商品详情"
            if type(product_id) is int and self._update_details(product_id, products, notice):
                return
            key = scope or label
        elif step.tool_name == PRICE_TOOL_NAME:
            ids = args.get("product_ids")
            targets = self._price_targets(scope, set(ids) if isinstance(ids, list) else set())
            if targets:
                for group in targets:
                    group.products = [p for p in products if p.product_id in group.source_ids]
                    group.notice = "" if group.products else notice or "没有符合价格条件的商品。"
                return
            key = label = "价格筛选"
        else:
            query = args.get("query") or (result or {}).get("query") or "商品搜索"
            brand = args.get("brand")
            label = f"{brand} {query}" if brand else str(query)
            key = scope or next(
                (k for k, group in self.groups.items() if self.is_refinement(group.label, label)),
                label,
            )
        self.groups[key] = SearchGroup(label, products, notice)

    def _update_details(self, product_id: int, products: list[ProductDTO], notice: str) -> bool:
        """按 ID 更新或移除单个商品，其余备选继续保留。"""
        matched = False
        for group in self.groups.values():
            if product_id not in group.source_ids:
                continue
            matched = True
            for index, item in enumerate(group.products):
                if item.product_id == product_id:
                    group.products[index : index + 1] = products
                    break
            else:
                group.products.extend(products)
            group.notice = f"商品 ID {product_id} {notice}" if notice else ""
        return matched

    def _price_targets(self, scope: str | None, ids: set[int]) -> list[SearchGroup]:
        """优先使用显式依赖，然后匹配整组 ID，避免同一候选出现在多组时误删。"""
        if scope is not None:
            return [self.groups[scope]]
        groups = list(reversed(self.groups.values()))
        if not ids:
            # 模型漏传范围时，已有品类只接受本组商品，纯价格查询仍可全库查找。
            return groups[:1] if groups and groups[0].label != "价格筛选" else []
        for group in groups:
            if ids == group.source_ids:
                return [group]
        for group in groups:
            if ids <= group.source_ids:
                return [group]
        return [group for group in groups if group.source_ids.intersection(ids)]

    def products(self) -> list[ProductDTO]:
        """按查询顺序去重，同一商品采用最新一次查询的事实。"""
        by_id: dict[int, ProductDTO] = {}
        for group in self.groups.values():
            for product in group.products:
                by_id[product.product_id] = product
        return list(by_id.values())

    def notices(self) -> str:
        """在部分命中时也明确哪些需求未完成。"""
        return "\n".join(
            f"「{group.label[:60]}」{group.notice}"
            for group in self.groups.values()
            if group.notice
        )
