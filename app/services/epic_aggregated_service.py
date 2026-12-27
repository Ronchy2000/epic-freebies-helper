"""聚合领取：把本期多个可领的免费 SKU 拼成一次结账。

Epic 的结账页支持一次带多个 offer，形如
``https://store.epicgames.com/purchase?offers=1-<sandboxId>-<offerId>&offers=...#/free-checkout``。
同一款游戏的 PC/Android/iOS 三个 SKU 可以尝试合并结账。

拼单前的关键一步是剔除「库里已有」的 SKU：``confirm-order`` 遇到已拥有的 offer 会整单
返回 404（``offers_ownership_unsatisfied`` / ``purchase_limit_error``），而订单历史接口
默认只返回最近 10 单，早年的领取记录根本不在里面，所以这里按商品页按钮文本判定——
逐条流程本来就要打开这些商品页，不额外增加请求。

上游的 ``_handle_instant_checkout`` 是给「商品页 + webPurchaseContainer 弹层」写的：
它的 ``_wait_for_purchase_state`` 每轮先等设备不支持弹窗、再扫整页文本、再遍历 hCaptcha
子帧，25 秒预算在聚合页上会被前置检查吃光，容器探测一次都执行不到（2026-11-24 实测，
超时前一条 checkout 容器日志都没有）。因此这里不复用它，单独走一条最短路径：

1. 逐个商品页读按钮，只保留真正的「Get / Add to Cart」，并从商品页结构化数据
   读取按钮背后真正的 ``sandboxId:offerId``（神秘游戏促销目录里的是占位 ID，
   直接拼进 ``/purchase?offers=...`` 会被 ``confirm-order`` 以
   ``invalid_offers_code_redemption_only`` 拒绝）；
2. 打开聚合结账页，等 ``Add to library`` 出现作为就绪信号；
3. 检查是否有可见的挑战面板；
4. 提交前复用上游零元护栏确认总价确实为 0；
5. 点击提交，以订单历史为准核账（页面信号只当线索）。

开关 ``EPIC_AGGREGATE_CLAIM`` 默认关闭。提交前可回退逐条领取，提交后只核账，
避免将延迟入账误判为可以再次提交。
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress
from dataclasses import dataclass

from hcaptcha_challenger.agent import AgentV
from loguru import logger
from models import PromotionGame
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from settings import settings

URL_AGGREGATED_CHECKOUT = "https://store.epicgames.com/purchase?{}#/free-checkout"
READY_SELECTOR = 'button:has-text("Add to library")'

CLAIM_BUTTON_MARKERS = ("GET", "ADD TO CART", "获取", "加入购物车")

READY_TIMEOUT_MS = 90_000
ORDER_TIMEOUT_MS = 120_000
POLL_INTERVAL_MS = 500
TRUE_VALUES = ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ClaimableSku:
    title: str
    namespace: str
    offer_id: str


def aggregate_claim_enabled() -> bool:
    return (os.getenv("EPIC_AGGREGATE_CLAIM") or "false").strip().lower() in TRUE_VALUES


def build_aggregated_checkout_url(promotions: list[ClaimableSku]) -> str:
    offers = "&".join(f"offers=1-{sku.namespace}-{sku.offer_id}" for sku in promotions)
    return URL_AGGREGATED_CHECKOUT.format(offers)


def _normalized(text: str) -> str:
    return " ".join(text.split()).upper()


async def _read_purchase_button(agent, page: Page, url: str, title: str) -> str | None:
    """返回商品页按钮的文本；按钮不可见或页面打不开时返回 None。"""

    if not await agent._goto_product_page(page, url, title):
        logger.warning(f"[agg] skipping {url} - product page is unavailable")
        return None
    button = await agent._find_purchase_cta(page, timeout_ms=8000)
    if not await agent._is_locator_visible(button):
        logger.info(f"[agg] skipping {url} - no purchase button on the page")
        return None
    try:
        if await button.is_disabled(timeout=2000):
            return None
        return _normalized(await button.inner_text(timeout=2000))
    except PlaywrightError:
        return None


def _is_claimable(button_text: str) -> bool:
    return _normalized(button_text) in CLAIM_BUTTON_MARKERS


async def _read_checkout_sku(page: Page) -> tuple[str, str] | None:
    """从商品页的 Product 结构化数据读取按钮背后真正的 sandboxId:offerId。"""

    with suppress(PlaywrightError):
        texts = await page.locator('script[type="application/ld+json"]').all_text_contents()
        for text in texts:
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            items = payload if isinstance(payload, list) else [payload]
            for item in items:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("@type")
                types = item_type if isinstance(item_type, list) else [item_type]
                if "Product" not in types:
                    continue
                sku = item.get("sku")
                if not isinstance(sku, str) or ":" not in sku:
                    continue
                sandbox_id, offer_id = sku.split(":", 1)
                if len(sandbox_id) == 32 and len(offer_id) == 32:
                    return sandbox_id, offer_id
    return None


async def collect_claimable(
    agent, page: Page, promotions: list[PromotionGame]
) -> list[ClaimableSku]:
    claimable: list[ClaimableSku] = []
    for promotion in promotions:
        if not promotion.id or not promotion.namespace or len(promotion.namespace) != 32:
            continue
        button_text = await _read_purchase_button(agent, page, promotion.url, promotion.title)
        if button_text is None:
            continue
        if not _is_claimable(button_text):
            logger.info(
                "[agg] skipping '{}' - purchase button reads '{}'",
                promotion.title,
                button_text or "<empty>",
            )
            continue
        checkout_sku = await _read_checkout_sku(page)
        if checkout_sku is None:
            logger.warning("[agg] skipping '{}' - no checkout SKU on product page", promotion.title)
            continue
        namespace, offer_id = checkout_sku
        if (namespace, offer_id) != (promotion.namespace, promotion.id):
            logger.info("[agg] resolved real SKU for '{}'", promotion.title)
        claimable.append(
            ClaimableSku(title=promotion.title, namespace=namespace, offer_id=offer_id)
        )
    return claimable


async def _wait_for_ready(page: Page) -> bool:
    deadline = asyncio.get_running_loop().time() + READY_TIMEOUT_MS / 1000
    button = page.locator(READY_SELECTOR).first
    while asyncio.get_running_loop().time() < deadline:
        with suppress(PlaywrightError):
            if await button.is_visible():
                return True
        await page.wait_for_timeout(POLL_INTERVAL_MS)
    return False


async def _wait_for_claimed_orders(agent, page: Page, wanted: set[str], url: str) -> set[str]:
    claimed: set[str] = set()
    deadline = asyncio.get_running_loop().time() + ORDER_TIMEOUT_MS / 1000
    while asyncio.get_running_loop().time() < deadline:
        await agent._raise_if_free_game_rate_limited(page, url)
        orders = await agent._recent_purchase_items()
        if orders is not None:
            claimed.update(item.offerId for item in orders if item.offerId in wanted)
        if claimed == wanted:
            return claimed
        await page.wait_for_timeout(3000)
    return claimed


async def _fail(agent, page: Page, url: str, reason: str) -> tuple[set[str], set[str]]:
    logger.warning(f"[agg] {reason} - falling back to per-item checkout")
    with suppress(Exception):
        await agent._capture_purchase_debug(page, "aggregated_checkout_failed", url)
    return set(), set()


async def claim_aggregated_batch(
    agent, page: Page, promotions: list[PromotionGame]
) -> tuple[set[str], set[str]]:
    """Return confirmed and pending offer IDs. Neither set should be submitted again."""
    if len(promotions) < 2:
        return set(), set()

    claimable = await collect_claimable(agent, page, promotions)
    if len(claimable) < 2:
        logger.info("[agg] fewer than 2 claimable SKU(s) left; using the per-item flow")
        return set(), set()

    url = build_aggregated_checkout_url(claimable)
    logger.info(
        "🧾 Aggregated claim: checking out {} free SKU(s) in a single order - {}",
        len(claimable),
        url,
    )

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except PlaywrightError as err:
        return await _fail(agent, page, url, f"navigation failed ({type(err).__name__})")

    ready = await _wait_for_ready(page)
    await agent._raise_if_free_game_rate_limited(page, url)
    if not ready:
        return await _fail(agent, page, url, "the aggregated checkout page never became ready")

    if await agent._any_challenge_view_visible(page):
        solved = await agent._resolve_checkout_security_check(
            page, AgentV(page=page, agent_config=settings), url
        )
        if not solved:
            return await _fail(agent, page, url, "the checkout security check could not be solved")

    button = page.locator(READY_SELECTOR).first
    await agent._raise_if_free_game_rate_limited(page, url)
    if await agent._any_challenge_view_visible(page):
        return await _fail(agent, page, url, "security check still visible")
    try:
        await button.click(trial=True, timeout=5000)
    except PlaywrightError:
        return await _fail(agent, page, url, "submit button is not actionable")

    await agent._assert_checkout_zero_total(page, url)
    try:
        await button.click(timeout=5000)
    except PlaywrightError as err:
        logger.warning("[agg] click outcome unknown | error={}", type(err).__name__)

    wanted = {sku.offer_id for sku in claimable}
    claimed = await _wait_for_claimed_orders(agent, page, wanted, url)
    pending = wanted - claimed
    logger.info("[agg] confirmed={} | pending={}", len(claimed), len(pending))
    return claimed, pending
