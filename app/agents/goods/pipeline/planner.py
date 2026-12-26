"""
============================================
商品任务规划器 - 复杂需求分解与参数校验
============================================
校验只读工具、步骤依赖和执行上限，无法完整执行的计划交回常规决策。
"""

import json
import re
from dataclasses import dataclass
from uuid import uuid4

from pydantic import JsonValue

from app.agents.llm.base import LLMMessage, ToolCall, ToolFunction
from app.agents.runtime import FunctionCallingRunner
from app.core.config import settings
from app.pkg.logging import app_logger

SEARCH_TOOL_NAME = "tool_semantic_product_search"
PRODUCT_TOOL_NAME = "tool_check_sku_stock_and_price"
PRICE_TOOL_NAME = "tool_search_products_by_price"
GOODS_TOOL_NAMES = frozenset({SEARCH_TOOL_NAME, PRODUCT_TOOL_NAME, PRICE_TOOL_NAME})
MAX_PLAN_STEPS = 5


@dataclass(frozen=True)
class PlannedCall:
    """独立查询以自身调用 ID 分组，价格筛选关联前置查询的调用 ID。"""

    call: ToolCall
    source_id: str | None = None


class TaskPlanner:
    """将组合需求转成可执行的分批查询。"""

    def __init__(self, planning_runner: FunctionCallingRunner | None = None):
        self.planning_runner = planning_runner

    @staticmethod
    def should_use_planning(user_message: str) -> bool:
        """识别组合意图、并列品类和复杂描述，允许只有一个连接词。"""
        return bool(
            re.search(
                r"配一台|配一套|组合|搭配|一套|分别买|每个都|各种|多个|比较|对比|哪个(?:好|更好|合适)"
                r"|\S\s*(?:和|与|以及|还有|另外|、)\s*\S",
                user_message,
            )
            or (len(user_message) > 30 and user_message.count("的") >= 2)
        )

    async def generate_plan(
        self, history: list[LLMMessage], decision: FunctionCallingRunner
    ) -> tuple[list[PlannedCall], dict[str, JsonValue]]:
        """规划与普通回答共用模型流和用量统计，解析失败也保留已返回用量。"""
        if self.planning_runner is None or not decision.max_tool_rounds:
            return [], {}
        usage: dict[str, JsonValue] = {}
        raw_plan = ""
        stream = self.planning_runner.run(history)
        try:
            async for step in stream:
                if step.type == "assistant" and step.message:
                    raw_plan = step.message.content or ""
                elif step.type == "done":
                    usage = step.usage
            return self.parse_plan(raw_plan, decision), usage
        except Exception as exc:
            app_logger.warning("商品规划失败，转入工具决策，异常类型={}", type(exc).__name__)
            return [], usage
        finally:
            await stream.aclose()

    @staticmethod
    def parse_plan(raw_plan: str, decision: FunctionCallingRunner) -> list[PlannedCall]:
        """按注册工具逐项校验，价格步骤只能引用先前的语义搜索。"""
        start, end = raw_plan.find("["), raw_plan.rfind("]")
        if start < 0 or end <= start:
            return []
        items = json.loads(raw_plan[start : end + 1])
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_PLAN_STEPS:
            return []

        plan: list[PlannedCall] = []
        filtered: set[str] = set()
        seen: set[tuple[str, str]] = set()
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("args"), dict):
                return []
            name = item.get("tool")
            if not isinstance(name, str) or name not in GOODS_TOOL_NAMES or name not in decision.tools:
                return []
            params = decision.tools[name].parameters.model_validate(item["args"])
            arguments = params.model_dump_json(exclude_none=True)
            source_id = None
            if name == PRICE_TOOL_NAME:
                source = item.get("source_step")
                if type(source) is not int or not 1 <= source <= len(plan):
                    return []
                parent = plan[source - 1].call
                if parent.function.name != SEARCH_TOOL_NAME or parent.id in filtered:
                    return []
                if item["args"].get("product_ids") is not None:
                    return []
                source_id = parent.id
                filtered.add(source_id)
            else:
                if (name, arguments) in seen or item.get("source_step") is not None:
                    return []
                seen.add((name, arguments))
            call = ToolCall(
                id=f"goods_{uuid4().hex}",
                function=ToolFunction(name=name, arguments=arguments),
            )
            plan.append(PlannedCall(call, source_id))

        # 只接管多项独立查询。轮数不足以执行全部批次时，交给常规决策。
        limit = settings.AGENT_MAX_TOOL_CALLS
        rounds = sum((size + limit - 1) // limit for size in (len(seen), len(filtered)))
        if len(seen) < 2 or rounds > decision.max_tool_rounds:
            return []
        return plan
