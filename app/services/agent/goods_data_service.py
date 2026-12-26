"""
============================================
商品数据服务 - 商品索引资料与实时规格查询
============================================
只读查询现有商品表，按召回顺序返回上架商品和在售规格，不执行商品写入。
数据库会话由调用方管理，每次工具调用和索引批次使用独立短会话。
"""

import re
import unicodedata
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import ClassVar
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import Row, Select, and_, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.exception import AppException
from app.core.config import settings
from app.models.goods import GoodsBrand, GoodsCategory, GoodsProduct, GoodsSku
from app.schemas.agent.goods_data import (
    BrandDTO,
    IndexBatch,
    IndexDocument,
    ProductDTO,
    SkuDTO,
)
from app.utils.time_ import TimeUtil


class GoodsDataService:
    """集中维护商品只读查询、品牌解析和索引资料组装规则。"""

    MAX_PRODUCT_IDS = 100
    MAX_INDEX_BATCH_SIZE = 500
    MAX_CATEGORY_DEPTH = 64
    # 索引保留较完整卖点；工具摘要限制描述长度，避免挤占会话上下文。
    MAX_INDEX_DESCRIPTION_CHARS = 6000
    MAX_PRODUCT_DESCRIPTION_CHARS = 1200
    BRAND_ALIASES: ClassVar[dict[str, str]] = {"apple": "苹果"}

    @staticmethod
    async def get_index_batch(
        db: AsyncSession,
        *,
        after_id: int = 0,
        limit: int = 100,
    ) -> IndexBatch:
        """按商品 ID 游标读取在售商品，多读一条以判断是否存在下一批。"""
        if isinstance(after_id, bool) or not isinstance(after_id, int) or after_id < 0:
            raise AppException(msg="商品索引游标必须为非负整数")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= GoodsDataService.MAX_INDEX_BATCH_SIZE
        ):
            raise AppException(
                msg=f"商品索引批次大小必须在 1 到 {GoodsDataService.MAX_INDEX_BATCH_SIZE} 之间"
            )
        # 全量建库可能跨过多次写入。增量从读取首批前的整秒开始，覆盖建库期间的变更。
        sync_start = await GoodsDataService.sync_cutoff(db) if after_id == 0 else None
        rows = await GoodsDataService._read_rows(
            db,
            GoodsDataService._index_statement()
            .where(GoodsProduct.id > after_id)
            .order_by(GoodsProduct.id.asc())
            .limit(limit + 1),
        )
        selected = rows[:limit]
        documents = await GoodsDataService._build_index_documents(db, selected)
        return IndexBatch(
            items=documents,
            next_after_id=documents[-1].product_id if documents else after_id,
            has_more=len(rows) > limit,
            sync_start=sync_start,
        )

    @staticmethod
    async def sync_cutoff(db: AsyncSession) -> datetime:
        """以数据库当前整秒为本次同步上界，当前秒仍可能有写入，留待下轮。"""
        now = await db.scalar(select(func.now()))
        if not isinstance(now, datetime):
            raise AppException(msg="无法获取数据库同步时间")
        return now.replace(microsecond=0)

    @staticmethod
    async def get_changed_products(
        db: AsyncSession,
        *,
        since: datetime,
        after_id: int,
        before: datetime,
        limit: int,
    ) -> list[tuple[datetime, int]]:
        """按更新时间和商品 ID 翻页，返回读取时的游标，包含下架记录。"""
        if not isinstance(since, datetime) or not isinstance(before, datetime):
            raise AppException(msg="同步时间参数类型错误")
        if type(after_id) is not int or after_id < 0 or not 1 <= limit <= 10000:
            raise AppException(msg="商品同步游标或批次大小无效")

        updated = GoodsProduct.updated_at
        rows = await GoodsDataService._read_rows(
            db,
            select(updated, GoodsProduct.id)
            .where(
                (updated > since) | ((updated == since) & (GoodsProduct.id > after_id)),
                updated < before,
            )
            .order_by(updated.asc(), GoodsProduct.id.asc())
            .limit(limit),
        )
        return [(timestamp, product_id) for timestamp, product_id in rows]

    @staticmethod
    async def get_index_documents(
        db: AsyncSession,
        product_ids: list[int],
    ) -> list[IndexDocument]:
        """读取指定上架商品的索引资料，缺失或下架的 ID 不返回。"""
        ids = GoodsDataService._product_ids(product_ids)
        if not ids:
            return []
        rows = await GoodsDataService._read_rows(
            db,
            GoodsDataService._index_statement().where(GoodsProduct.id.in_(ids)),
        )
        documents = await GoodsDataService._build_index_documents(db, rows)
        by_id = {document.product_id: document for document in documents}
        return [by_id[product_id] for product_id in ids if product_id in by_id]

    @staticmethod
    async def resolve_brands(db: AsyncSession, name: str) -> list[BrandDTO]:
        """规范化品牌全名、括号别名和明确别名，歧义时保留所有候选。"""
        if not isinstance(name, str) or not name.strip() or len(name) > 100:
            raise AppException(msg="品牌名称不能为空且不能超过 100 个字符")
        normalized = GoodsDataService._normalize_brand(name)
        target = GoodsDataService.BRAND_ALIASES.get(normalized, normalized)
        rows = await GoodsDataService._read_rows(
            db,
            select(GoodsBrand.id, GoodsBrand.name).order_by(GoodsBrand.id.asc()),
        )
        candidates: list[BrandDTO] = []
        for brand_id, brand_name in rows:
            aliases = GoodsDataService._brand_names(brand_name)
            if target in aliases or normalized in aliases:
                candidates.append(BrandDTO(id=brand_id, name=brand_name))
        return candidates

    @staticmethod
    async def get_products(
        db: AsyncSession,
        product_ids: list[int],
        *,
        brand_id: int | None = None,
    ) -> list[ProductDTO]:
        """一次关联查询核验商品与 SKU，按输入 ID 顺序组装实时商品事实。"""
        ids = GoodsDataService._product_ids(product_ids)
        if brand_id is not None and (
            isinstance(brand_id, bool) or not isinstance(brand_id, int) or brand_id <= 0
        ):
            raise AppException(msg="品牌 ID 必须为正整数")
        if not ids:
            return []
        statement = (
            select(GoodsProduct, GoodsBrand.name, GoodsCategory.name, GoodsSku)
            .outerjoin(GoodsBrand, GoodsBrand.id == GoodsProduct.brand_id)
            .outerjoin(GoodsCategory, GoodsCategory.id == GoodsProduct.category_id)
            # 规格过滤放在关联条件中，保留没有在售规格的商品以明确告知用户。
            .outerjoin(
                GoodsSku,
                and_(GoodsSku.product_id == GoodsProduct.id, GoodsSku.status == 1),
            )
            .where(GoodsProduct.id.in_(ids), GoodsProduct.status == 1)
            .order_by(GoodsProduct.id.asc(), GoodsSku.id.asc())
            .execution_options(populate_existing=True)
        )
        if brand_id is not None:
            statement = statement.where(GoodsProduct.brand_id == brand_id)
        rows = await GoodsDataService._read_rows(db, statement)
        queried_at = TimeUtil.get_date().astimezone(ZoneInfo(settings.AGENT_TIMEZONE))
        return GoodsDataService._assemble_products(rows, ids, queried_at)

    @staticmethod
    async def keyword_search(
        db: AsyncSession,
        query: str,
        *,
        brand_id: int | None = None,
        limit: int = 10,
    ) -> list[ProductDTO]:
        """独立关键词查询返回核验后的完整商品资料。"""
        ids = await GoodsDataService.keyword_search_ids(db, query, brand_id=brand_id, limit=limit)
        return await GoodsDataService.get_products(db, ids, brand_id=brand_id)

    @staticmethod
    async def keyword_search_ids(
        db: AsyncSession,
        query: str,
        *,
        brand_id: int | None = None,
        limit: int = 10,
    ) -> list[int]:
        """混合检索只读取关键词候选 ID，融合排序后统一回查规格和库存。"""
        if not isinstance(query, str) or not query.strip():
            return []
        if limit <= 0 or limit > GoodsDataService.MAX_PRODUCT_IDS:
            raise AppException(msg="关键词搜索数量必须在 1 到 100 之间")

        # 构建关键词匹配条件（名称、品牌、类目包含关键词）
        keyword = f"%{query.strip()}%"
        conditions = [
            GoodsProduct.status == 1,
            (
                GoodsProduct.name.like(keyword)
                | GoodsBrand.name.like(keyword)
                | GoodsCategory.name.like(keyword)
            ),
        ]
        if brand_id is not None:
            conditions.append(GoodsProduct.brand_id == brand_id)

        # 先按商品聚合，避免多规格商品占满行数限额，保留稳定的召回顺序。
        statement = (
            select(GoodsProduct.id)
            .outerjoin(GoodsBrand, GoodsBrand.id == GoodsProduct.brand_id)
            .outerjoin(GoodsCategory, GoodsCategory.id == GoodsProduct.category_id)
            .join(GoodsSku, GoodsSku.product_id == GoodsProduct.id)
            .where(*conditions, GoodsSku.status == 1)
            .group_by(GoodsProduct.id)
            .order_by(func.min(GoodsSku.price).asc(), GoodsProduct.id.asc())
            .limit(limit)
        )
        rows = await GoodsDataService._read_rows(db, statement)
        return [row[0] for row in rows]

    @staticmethod
    async def get_products_by_price(
        db: AsyncSession,
        *,
        min_price: Decimal | None,
        max_price: Decimal | None,
        brand_id: int | None = None,
        product_ids: list[int] | None = None,
        limit: int,
    ) -> list[ProductDTO]:
        """
        按在售 SKU 售价区间筛选上架商品，只返回命中区间的规格。

        参数:
            db: 数据库会话。
            min_price: 最低售价（含边界），与 max_price 至少提供一个。
            max_price: 最高售价（含边界）。
            brand_id: 可选品牌约束，必须为正整数。
            product_ids: 可选商品 ID 范围限定，用于在语义搜索结果内按价格筛选。
            limit: 最多返回的商品数量。

        返回:
            按命中规格最低售价升序排列的商品事实列表。

        异常:
            AppException: 价格区间、数量或品牌参数非法，或商品数据查询失败。
        """
        GoodsDataService._validate_price_range(min_price, max_price)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= GoodsDataService.MAX_PRODUCT_IDS
        ):
            raise AppException(
                msg=f"价格筛选数量必须在 1 到 {GoodsDataService.MAX_PRODUCT_IDS} 之间"
            )
        if brand_id is not None and (
            isinstance(brand_id, bool) or not isinstance(brand_id, int) or brand_id <= 0
        ):
            raise AppException(msg="品牌 ID 必须为正整数")
        if product_ids is not None:
            if not product_ids or any(
                not isinstance(item, int) or isinstance(item, bool) or item <= 0
                for item in product_ids
            ):
                raise AppException(msg="商品 ID 范围必须为正整数列表")

        sku_conditions = [GoodsSku.status == 1]
        if min_price is not None:
            sku_conditions.append(GoodsSku.price >= min_price)
        if max_price is not None:
            sku_conditions.append(GoodsSku.price <= max_price)
        # 先按命中规格的最低售价选出候选商品，保证结果顺序确定且受数量限制。
        lowest_price = func.min(GoodsSku.price).label("lowest_price")
        id_statement = (
            select(GoodsSku.product_id, lowest_price)
            .join(GoodsProduct, GoodsProduct.id == GoodsSku.product_id)
            .where(GoodsProduct.status == 1, *sku_conditions)
            .group_by(GoodsSku.product_id)
            .order_by(lowest_price.asc(), GoodsSku.product_id.asc())
            .limit(limit)
        )
        if brand_id is not None:
            id_statement = id_statement.where(GoodsProduct.brand_id == brand_id)
        # 如果指定了商品 ID 范围，只在这些商品内筛选价格。
        if product_ids is not None:
            id_statement = id_statement.where(GoodsSku.product_id.in_(product_ids))
        ids = [row[0] for row in await GoodsDataService._read_rows(db, id_statement)]
        if not ids:
            return []
        statement = (
            select(GoodsProduct, GoodsBrand.name, GoodsCategory.name, GoodsSku)
            .outerjoin(GoodsBrand, GoodsBrand.id == GoodsProduct.brand_id)
            .outerjoin(GoodsCategory, GoodsCategory.id == GoodsProduct.category_id)
            # 规格关联只保留命中价格区间的在售 SKU，返回事实与筛选条件一致。
            .outerjoin(
                GoodsSku,
                and_(GoodsSku.product_id == GoodsProduct.id, *sku_conditions),
            )
            .where(GoodsProduct.id.in_(ids), GoodsProduct.status == 1)
            .order_by(GoodsProduct.id.asc(), GoodsSku.id.asc())
            .execution_options(populate_existing=True)
        )
        rows = await GoodsDataService._read_rows(db, statement)
        queried_at = TimeUtil.get_date().astimezone(ZoneInfo(settings.AGENT_TIMEZONE))
        return GoodsDataService._assemble_products(rows, ids, queried_at)

    @staticmethod
    async def get_product(db: AsyncSession, product_id: int) -> ProductDTO | None:
        """查询单个上架商品，不存在或下架时返回空值。"""
        products = await GoodsDataService.get_products(db, [product_id])
        return products[0] if products else None

    @staticmethod
    def _index_statement() -> Select:
        """索引读取也以 MySQL 上架状态为准，保留异常关联供显式检查。"""
        return (
            select(GoodsProduct, GoodsBrand.name, GoodsCategory.name)
            .outerjoin(GoodsBrand, GoodsBrand.id == GoodsProduct.brand_id)
            .outerjoin(GoodsCategory, GoodsCategory.id == GoodsProduct.category_id)
            .where(GoodsProduct.status == 1)
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def _build_index_documents(
        db: AsyncSession,
        rows: Sequence[Row],
    ) -> list[IndexDocument]:
        """批量读取类目映射，在内存中构建路径，避免逐商品查询父类目。"""
        if not rows:
            return []
        category_rows = await GoodsDataService._read_rows(
            db, select(GoodsCategory.id, GoodsCategory.name, GoodsCategory.parent_id)
        )
        categories = {
            category_id: (name, parent_id) for category_id, name, parent_id in category_rows
        }
        documents: list[IndexDocument] = []
        try:
            for product, brand_name, category_name in rows:
                GoodsDataService._validate_related_names(brand_name, category_name)
                documents.append(
                    IndexDocument(
                        product_id=product.id,
                        brand_id=product.brand_id,
                        category_id=product.category_id,
                        name=product.name,
                        brand_name=brand_name,
                        category_name=category_name,
                        category_path=GoodsDataService._category_path(
                            product.category_id, categories
                        ),
                        description=(product.description or "")[
                            : GoodsDataService.MAX_INDEX_DESCRIPTION_CHARS
                        ],
                        updated_at=product.updated_at,
                    )
                )
        except ValidationError as exc:
            raise AppException(msg="商品索引资料异常，请联系管理员") from exc
        return documents

    @staticmethod
    def _assemble_products(
        rows: Sequence[Row],
        ids: list[int],
        queried_at: datetime,
    ) -> list[ProductDTO]:
        """按关联查询行组装商品事实，保持输入 ID 顺序并计算可售状态。"""
        products: dict[int, ProductDTO] = {}
        try:
            for product, brand_name, category_name, sku in rows:
                GoodsDataService._validate_related_names(brand_name, category_name)
                if product.id not in products:
                    products[product.id] = ProductDTO(
                        product_id=product.id,
                        name=product.name,
                        brand_id=product.brand_id,
                        brand_name=brand_name,
                        category_id=product.category_id,
                        category_name=category_name,
                        cover_image=product.cover_image or "",
                        description=(product.description or "")[
                            : GoodsDataService.MAX_PRODUCT_DESCRIPTION_CHARS
                        ],
                        spec_type=product.spec_type,
                        availability="no_active_skus",
                        queried_at=queried_at,
                    )
                result = products[product.id]
                if sku is not None:
                    result.skus.append(
                        SkuDTO(
                            sku_id=sku.id,
                            sku_code=sku.sku_code,
                            spec_name=sku.spec_name,
                            price=sku.price,
                            stock=sku.stock,
                        )
                    )
            for result in products.values():
                if result.skus:
                    result.availability = (
                        "in_stock" if any(sku.stock > 0 for sku in result.skus) else "out_of_stock"
                    )
        except ValidationError as exc:
            raise AppException(msg="商品或规格数据异常，请联系管理员") from exc
        return [products[product_id] for product_id in ids if product_id in products]

    @staticmethod
    def _category_path(
        category_id: int,
        categories: dict[int, tuple[str, int | None]],
    ) -> list[str]:
        """构建从根类目到当前类目的路径，遇到缺失、环或异常深度时终止。"""
        path: list[str] = []
        visited: set[int] = set()
        current_id: int | None = category_id
        while current_id is not None:
            if current_id in visited or len(path) >= GoodsDataService.MAX_CATEGORY_DEPTH:
                raise AppException(msg="商品类目层级异常，请联系管理员")
            category = categories.get(current_id)
            if category is None or not category[0]:
                raise AppException(msg="商品类目关联异常，请联系管理员")
            visited.add(current_id)
            path.append(category[0])
            current_id = category[1]
        return list(reversed(path))

    @staticmethod
    def _product_ids(product_ids: list[int]) -> list[int]:
        """限制查询范围并去重，保持调用方给定的语义召回排序。"""
        if len(product_ids) > GoodsDataService.MAX_PRODUCT_IDS:
            raise AppException(msg=f"单次最多查询 {GoodsDataService.MAX_PRODUCT_IDS} 个商品")
        if any(
            isinstance(item, bool) or not isinstance(item, int) or item <= 0 for item in product_ids
        ):
            raise AppException(msg="商品 ID 必须为正整数")
        return list(dict.fromkeys(product_ids))

    @staticmethod
    def _validate_price_range(min_price: Decimal | None, max_price: Decimal | None) -> None:
        """价格边界必须为非负 Decimal，至少提供一个且下限不高于上限。"""
        for value in (min_price, max_price):
            if value is not None and (not isinstance(value, Decimal) or value < 0):
                raise AppException(msg="价格边界必须为非负数值")
        if min_price is None and max_price is None:
            raise AppException(msg="至少提供最低价格或最高价格")
        if min_price is not None and max_price is not None and min_price > max_price:
            raise AppException(msg="最低价格不能高于最高价格")

    @staticmethod
    def _normalize_brand(name: str) -> str:
        """统一全半角、大小写及空白，不做模糊猜测或品牌 ID 硬编码。"""
        return "".join(unicodedata.normalize("NFKC", name).casefold().split())

    @staticmethod
    def _brand_names(name: str) -> set[str]:
        """
        从品牌名称中提取所有可能的别名。

        支持格式：
        - "Nike (耐克)" → {"nike", "耐克"}
        - "苹果 Apple" → {"苹果", "apple"}
        - "华为（HUAWEI）" → {"华为", "huawei"}

        参数:
            name: 品牌名称。

        返回:
            所有可能的品牌别名集合（已规范化）。
        """
        if not name:
            return set()

        normalized = GoodsDataService._normalize_brand(name)
        parts: set[str] = {normalized}

        # 提取括号内的别名（支持中英文括号）
        import re
        bracket_patterns = [
            r"^([^（(]+)[（(]([^）)]+)[）)]",  # 匹配 "中文(英文)" 或 "中文（英文）"
        ]
        for pattern in bracket_patterns:
            matches = re.findall(pattern, name)
            for before_bracket, inside_bracket in matches:
                # 添加括号前的部分
                before_alias = GoodsDataService._normalize_brand(before_bracket)
                if before_alias:
                    parts.add(before_alias)
                # 添加括号内的部分
                inside_alias = GoodsDataService._normalize_brand(inside_bracket)
                if inside_alias:
                    parts.add(inside_alias)

        # 提取空格分隔的多语言名称
        # 例如 "苹果 Apple" → {"苹果", "apple"}
        space_parts = name.split()
        if len(space_parts) > 1:
            for part in space_parts:
                alias = GoodsDataService._normalize_brand(part)
                if alias:
                    parts.add(alias)

        return parts

    @staticmethod
    def _validate_related_names(brand_name: str | None, category_name: str | None) -> None:
        """缺失品牌或类目关联属于数据错误，不能伪装成商品不存在。"""
        if (
            not brand_name
            or not brand_name.strip()
            or not category_name
            or not category_name.strip()
        ):
            raise AppException(msg="商品品牌或类目关联异常，请联系管理员")

    @staticmethod
    async def _read_rows(db: AsyncSession, statement: Select) -> Sequence[Row]:
        """读取查询结果，屏蔽数据库内部错误细节，不提交或修改调用方事务。"""
        try:
            return (await db.execute(statement)).all()
        except SQLAlchemyError as exc:
            raise AppException(msg="商品数据查询失败，请稍后重试") from exc
