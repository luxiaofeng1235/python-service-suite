"""
============================================
商品智能体服务 - 语义召回与实时商品事实编排
============================================
以短数据库会话查询品牌和商品，复用公共会话、工具调用及流式响应机制。
向量库仅提供候选，售价、库存和上下架状态始终以本轮 MySQL 查询为准。
"""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agents.goods import create_goods_agent
from app.agents.goods.pipeline import BudgetGuard
from app.agents.llm.base import LLMAdapter
from app.common.exception import AppException
from app.core.config import settings
from app.database import async_session
from app.pkg.logging import app_logger
from app.schemas.agent.chat import AgentChatRequest, AgentStreamEvent
from app.schemas.agent.goods_data import IndexBatch, ProductDTO
from app.services.agent.chat_service import AgentChatService
from app.services.agent.goods_data_service import GoodsDataService
from app.services.agent.goods_vector_service import GoodsVectorService
from app.utils.time_ import TimeUtil

MAX_TOOL_RESULT_BYTES = 55000
MAX_PRODUCT_DESCRIPTION_CHARS = 1000
RRF_RANK_CONSTANT = 60
SYNC_BATCH_SIZE = 1000
RECALL_TIMEOUT_RATIO = 0.8


class GoodsService:
    """绑定商品只读工具，不向模型暴露数据库写入和索引维护能力。"""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        llm: LLMAdapter | None = None,
        vector_service: GoodsVectorService | None = None,
    ):
        self.session_factory = session_factory or async_session
        self.llm = llm
        self._index_update_lock = asyncio.Lock()
        self.vector_service = vector_service if vector_service is not None else GoodsVectorService()

    @staticmethod
    def _check_enabled() -> None:
        """在创建会话和调用外部服务前确认商品功能已开启。"""
        if not settings.GOODS_AGENT_ENABLED:
            raise AppException(msg="商品 Agent 未启用")

    def _chat_service(self, user_message: str = "") -> AgentChatService:
        """复用公共聊天存储，由后台登录身份校验会话归属。"""
        price_handler = self._guard_price_handler(user_message)
        runner = create_goods_agent(
            self.search_products,
            self.get_product,
            price_handler,
            llm=self.llm,
        )
        return AgentChatService(runner, session_factory=self.session_factory)

    def _guard_price_handler(
        self, user_message: str
    ) -> Callable[..., Awaitable[dict[str, JsonValue]]]:
        """
        总预算没有单品价格条件时，强制去掉价格工具的筛选参数。

        商品价格区间继续用于筛选，总预算只由总结阶段检查超支。
        """
        budget, has_price_filter = BudgetGuard.parse(user_message)
        should_clear_price_filter = budget is not None and not has_price_filter

        async def guarded(
            min_price: Decimal | None = None,
            max_price: Decimal | None = None,
            brand: str | None = None,
            product_ids: list[int] | None = None,
        ) -> dict[str, JsonValue]:
            if should_clear_price_filter:
                if not product_ids:
                    raise AppException(msg="请先查询组合中的商品，总预算用于整套估算")
                min_price = Decimal("0")
                max_price = None
            return await self.search_products_by_price(
                min_price=min_price, max_price=max_price, brand=brand, product_ids=product_ids
            )

        return guarded

    async def stream_chat(
        self, req: AgentChatRequest, user_id: int
    ) -> AsyncIterator[AgentStreamEvent]:
        """按现有事件协议执行一次商品查询，退出时关闭底层生成器。"""
        self._check_enabled()
        stream = self._chat_service(req.message).stream_chat(req, user_id)
        try:
            async for event in stream:
                yield event
        finally:
            await stream.aclose()

    async def stream_sse(self, req: AgentChatRequest, user_id: int) -> AsyncIterator[str]:
        """输出 SSE 的 JSON 数据载荷，不改变通用事件字段。"""
        stream = self.stream_chat(req, user_id)
        try:
            async for event in stream:
                yield event.model_dump_json(exclude_none=True)
        finally:
            await stream.aclose()

    async def load_index_batch(self, *, after_id: int = 0, limit: int = 100) -> IndexBatch:
        """为向量首次建库提供游标批次，每批读取后立即归还数据库连接。"""
        async with self.session_factory() as db:
            return await GoodsDataService.get_index_batch(db, after_id=after_id, limit=limit)

    async def refresh_index(self, product_ids: list[int]) -> None:
        """手动更新指定商品及下架记录，保留后台增量同步游标。"""
        self._check_enabled()
        if not product_ids:
            return
        async with self._index_update_lock:
            async with self.session_factory() as db:
                documents = await GoodsDataService.get_index_documents(db, product_ids)
            await self.vector_service.ensure_initialized(self.load_index_batch)
            current_ids = {doc.product_id for doc in documents}
            await self.vector_service.sync_incremental(
                documents, removed_ids=[pid for pid in product_ids if pid not in current_ids]
            )

    async def rebuild_index(self) -> None:
        """完整重建索引，失败时保留上一代。"""
        self._check_enabled()
        async with self._index_update_lock:
            await self.vector_service.rebuild(self.load_index_batch)

    async def sync_changed_products(self, since: datetime | None = None) -> int:
        """串行执行索引维护，避免并发批次覆盖新数据或回退游标。"""
        self._check_enabled()
        async with self._index_update_lock:
            await self.vector_service.ensure_initialized(self.load_index_batch)
            async with self.session_factory() as db:
                cutoff = await GoodsDataService.sync_cutoff(db)
            cursor = await self.vector_service.get_sync_cursor()
            start = (since, 0) if since is not None else cursor or (cutoff - timedelta(days=1), 0)
            return await self._sync_batches(start, cutoff, cursor, manual=since is not None)

    async def _sync_batches(
        self,
        start: tuple[datetime, int],
        cutoff: datetime,
        saved: tuple[datetime, int] | None,
        *,
        manual: bool,
    ) -> int:
        """游标取自同一批查询结果。每批全部读取完毕后归还连接，再进行向量化。"""
        total = 0
        while True:
            async with self.session_factory() as db:
                changes = await GoodsDataService.get_changed_products(
                    db, since=start[0], after_id=start[1], before=cutoff, limit=SYNC_BATCH_SIZE
                )
                if not changes:
                    break
                product_ids = [pid for _, pid in changes]
                documents = []
                limit = GoodsDataService.MAX_PRODUCT_IDS
                for offset in range(0, len(product_ids), limit):
                    batch = product_ids[offset : offset + limit]
                    documents.extend(await GoodsDataService.get_index_documents(db, batch))

            active_ids = {doc.product_id for doc in documents}
            removed_ids = [pid for pid in product_ids if pid not in active_ids]
            start = changes[-1]
            # 手动同步可能只覆盖部分时间范围，保留后台游标，避免跳过未读变更。
            checkpoint = saved if manual else start
            await self.vector_service.sync_incremental(
                documents,
                checkpoint[0] if checkpoint else None,
                last_sync_id=checkpoint[1] if checkpoint else 0,
                removed_ids=removed_ids,
            )
            total += len(changes)
            if len(changes) < SYNC_BATCH_SIZE:
                break
        return total

    async def _resolve_brand(
        self, brand: str, **context: JsonValue
    ) -> tuple[int | None, JsonValue, dict[str, JsonValue] | None]:
        """解析品牌约束；不存在或有歧义时返回可直接回复的工具结果。"""
        # 品牌解析结束后关闭事务，向量和模型请求不占用这条数据库连接。
        async with self.session_factory() as db:
            brands = await GoodsDataService.resolve_brands(db, brand)
        if not brands:
            return None, None, self._result([], reason="brand_not_found", brand=brand, **context)
        if len(brands) > 1:
            return None, None, self._result(
                [],
                reason="brand_ambiguous",
                brand=brand,
                brand_candidates=[item.model_dump(mode="json") for item in brands],
                **context,
            )
        return brands[0].id, brands[0].model_dump(mode="json"), None

    async def search_products(self, query: str, brand: str | None = None) -> dict[str, JsonValue]:
        """
        混合检索：向量搜索 + 关键词搜索，使用 RRF 融合排序。

        向量搜索擅长语义理解，关键词搜索擅长精确匹配，两者结合提升召回质量。
        """
        brand_id = None
        brand_data = None
        if brand is not None:
            brand_id, brand_data, error = await self._resolve_brand(brand, query=query)
            if error is not None:
                return error

        recall_limit = min(settings.GOODS_SEARCH_TOP_K * 2, GoodsDataService.MAX_PRODUCT_IDS)

        async def vector_search() -> list[int]:
            # 给关键词命中后的实时核验留出时间，索引冷启动也允许降级。
            async with asyncio.timeout(settings.AGENT_TOOL_TIMEOUT * RECALL_TIMEOUT_RATIO):
                await self.vector_service.ensure_initialized(self.load_index_batch)
                hits = await self.vector_service.search(
                    query, brand_id=brand_id, top_k=recall_limit
                )
            return [hit.product_id for hit in hits]

        async def keyword_search() -> list[int]:
            async with asyncio.timeout(settings.AGENT_TOOL_TIMEOUT * RECALL_TIMEOUT_RATIO):
                async with self.session_factory() as db:
                    return await GoodsDataService.keyword_search_ids(
                        db, query, brand_id=brand_id, limit=recall_limit
                    )

        results = await asyncio.gather(vector_search(), keyword_search(), return_exceptions=True)
        scores: dict[int, float] = {}
        failed = False
        for source, ids in zip(("向量", "关键词"), results, strict=True):
            if isinstance(ids, asyncio.CancelledError):
                raise ids
            if isinstance(ids, Exception):
                failed = True
                app_logger.warning("商品{}召回异常，异常类型={}", source, type(ids).__name__)
                continue
            for rank, product_id in enumerate(ids, start=1):
                scores[product_id] = scores.get(product_id, 0) + 1 / (RRF_RANK_CONSTANT + rank)

        sorted_ids = sorted(scores, key=scores.__getitem__, reverse=True)
        sorted_ids = sorted_ids[: settings.GOODS_SEARCH_TOP_K]
        products: list[ProductDTO] = []
        if sorted_ids:
            async with self.session_factory() as db:
                products = await GoodsDataService.get_products(db, sorted_ids, brand_id=brand_id)
            products = [p for p in products if p.availability != "no_active_skus"]
            products = products[: settings.GOODS_SEARCH_RESULT_LIMIT]
        if failed and not products:
            raise AppException(msg="商品检索暂时失败，请稍后重试")
        return self._result(
            products, query=query, brand=brand_data, reason=None if products else "no_match"
        )

    async def search_products_by_price(
        self,
        min_price: Decimal | None = None,
        max_price: Decimal | None = None,
        brand: str | None = None,
        product_ids: list[int] | None = None,
    ) -> dict[str, JsonValue]:
        """按价格区间筛选在售商品，价格事实始终以本轮 MySQL 查询为准。"""
        # 价格边界与 SKU 售价一致，序列化为两位小数字符串，避免浮点误差。
        price_context: dict[str, JsonValue] = {
            "min_price": format(min_price, ".2f") if min_price is not None else None,
            "max_price": format(max_price, ".2f") if max_price is not None else None,
        }
        brand_id = None
        brand_data = None
        if brand is not None:
            brand_id, brand_data, error = await self._resolve_brand(brand, **price_context)
            if error is not None:
                return error
        async with self.session_factory() as db:
            products = await GoodsDataService.get_products_by_price(
                db,
                min_price=min_price,
                max_price=max_price,
                brand_id=brand_id,
                product_ids=product_ids,
                limit=settings.GOODS_SEARCH_RESULT_LIMIT,
            )
        return self._result(
            products,
            brand=brand_data,
            reason=None if products else "no_match",
            **price_context,
        )

    async def get_product(self, product_id: int) -> dict[str, JsonValue]:
        """每次都查询当前商品数据，不把历史记录中的价格库存作为事实。"""
        async with self.session_factory() as db:
            product = await GoodsDataService.get_product(db, product_id)
        return self._result(
            [product] if product is not None else [],
            product_id=product_id,
            reason=None if product is not None else "not_available",
        )

    @staticmethod
    def _result(products: list[ProductDTO], **context: JsonValue) -> dict[str, JsonValue]:
        """限制工具结果体积，优先缩减描述和候选，不截断价格库存事实。"""
        serialized = [product.model_dump(mode="json") for product in products]
        truncated = False
        for product in serialized:
            description = product["description"]
            if len(description) > MAX_PRODUCT_DESCRIPTION_CHARS:
                product["description"] = description[:MAX_PRODUCT_DESCRIPTION_CHARS]
                truncated = True
        result: dict[str, JsonValue] = {
            "ok": True,
            "found": bool(serialized),
            "queried_at": TimeUtil.get_date().astimezone(ZoneInfo(settings.AGENT_TIMEZONE)).isoformat(),
            "products": serialized,
            **context,
        }

        def encoded_size() -> int:
            """按公共运行器实际采用的 JSON 编码计算字节数。"""
            return len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode())

        if encoded_size() > MAX_TOOL_RESULT_BYTES:
            for product in serialized:
                product["description"] = ""
            truncated = True
        while len(serialized) > 1 and encoded_size() > MAX_TOOL_RESULT_BYTES:
            serialized.pop()
            truncated = True
        if encoded_size() > MAX_TOOL_RESULT_BYTES:
            raise AppException(msg="商品规格信息过多，请缩小查询范围后重试")
        if truncated:
            result["truncated"] = True
        return result
