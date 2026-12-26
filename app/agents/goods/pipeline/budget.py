"""
============================================
商品预算约束处理 - 总预算识别与组合估算
============================================
区分单品价格和总预算，按独立购买需求各取一个有货规格计算参考金额。
"""

import re
from decimal import Decimal

from app.agents.goods.pipeline.search_strategy import SearchGroup

_AMOUNT = r"\d+(?:\.\d+)?"
_UNIT = r"\s*(?:元|块钱|块)?"
_RANGE = r"\s*(?:-|–|—|~|～|到|至)\s*"
_TOTAL = (
    rf"(?P<amount>{_AMOUNT}){_UNIT}(?:{_RANGE}(?P<upper>{_AMOUNT}){_UNIT})?"
    r"\s*(?:以内|以下|左右)?"
)
_BUDGET = re.compile(r"(?:总预算|预算|总共|一共|总价|控制在)[^\d，。；,]{0,12}" + _TOTAL)
_BUDGET_AFTER_COMBO = re.compile(r"(?:配一台|配一套|搭配一套)\s*" + _TOTAL)
_BUDGET_BEFORE_COMBO = re.compile(_TOTAL + r"\s*(?:搭配|组合|配一台|配一套)")
_UNIT_PRICE = re.compile(
    rf"{_AMOUNT}{_UNIT}(?:{_RANGE}{_AMOUNT}|以上|以下|以内|左右)"
    rf"|(?:不超过|不高于|低于|高于|至少|最多)\s*{_AMOUNT}"
)


class BudgetGuard:
    """统一价格工具与推荐阶段对用户金额的解释。"""

    @staticmethod
    def parse(message: str) -> tuple[Decimal | None, bool]:
        """提取总预算和是否另有单品价格条件，显式预算区间取上限。"""
        match = (
            _BUDGET.search(message)
            or _BUDGET_AFTER_COMBO.search(message)
            or _BUDGET_BEFORE_COMBO.search(message)
        )
        if match:
            remaining = message[: match.start()] + " " + message[match.end() :]
            total = match["upper"] or match["amount"]
            return Decimal(total), bool(_UNIT_PRICE.search(remaining))
        if _UNIT_PRICE.search(message):
            return None, True
        amount = re.fullmatch(rf"\s*({_AMOUNT})\s*(?:元|块)\s*", message)
        if amount:
            return Decimal(amount[1]), False
        return None, bool(re.search(rf"{_AMOUNT}\s*(?:元|块)", message))

    @classmethod
    def estimate(cls, message: str, groups: list[SearchGroup]) -> str:
        """在本轮候选中按有库存的最低价估算，缺项或重复命中时不推算整套总价。"""
        budget, _ = cls.parse(message)
        if budget is None or not groups:
            return ""
        if re.search(r"对比|比较|哪个(?:好|更好|合适)|二选一|或者", message):
            return ""

        selected: dict[int, int] = {}
        total = Decimal("0")
        for group in groups:
            if not group.products:
                return "本轮未查齐所需商品，暂时无法估算整套金额。"
            candidates = [
                (sku.price, product.product_id, sku.sku_id)
                for product in group.products
                for sku in product.skus
                if sku.stock > 0
            ]
            if not candidates:
                return f"「{group.label[:60]}」暂无可购买的规格，无法估算整套金额。"
            price, product_id, sku_id = min(candidates)
            if product_id in selected:
                return "多个需求命中了同一款商品，暂无法确认整套金额。"
            selected[product_id] = sku_id
            total += price

        items = "、".join(f"商品 {pid}（SKU {sku}）" for pid, sku in selected.items())
        note = f"按本轮每项需求各选一个最低价有货规格估算，{items}，合计 ¥{total:.2f}"
        if total > budget:
            return f"{note}，超出预算 ¥{total - budget:.2f}。"
        return f"{note}，在 ¥{budget:.2f} 预算内。"
