"""聚合领取：把本期多个可领的免费 SKU 拼成一次结账。

Epic 的结账页支持一次带多个 offer，形如
``https://store.epicgames.com/purchase?offers=1-<sandboxId>-<offerId>&offers=...#/``。
一次结账只过一次验证码、只产生一封订单邮件；同一款游戏的 PC/Android/iOS 三个 SKU 也不必
分别走三遍商品页 -> Get -> 结账。

拼单前的关键一步是剔除「库里已有」的 SKU：``confirm-order`` 遇到已拥有的 offer 会整单
返回 404（``offers_ownership_unsatisfied`` / ``purchase_limit_error``），而订单历史接口
默认只返回最近 10 单，早年的领取记录根本不在里面，所以这里按商品页按钮文本判定——
逐条流程本来就要打开这些商品页，不额外增加请求。

上游的 ``_handle_instant_checkout`` 是给「商品页 + webPurchaseContainer 弹层」写的：
它的 ``_wait_for_purchase_state`` 每轮先等设备不支持弹窗、再扫整页文本、再遍历 hCaptcha
子帧，25 秒预算在聚合页上会被前置检查吃光，容器探测一次都执行不到（2026-11-24 实测，
超时前一条 checkout 容器日志都没有）。因此这里不复用它，单独走一条最短路径：

1. 逐个商品页读按钮，只保留真正的「Get / Add to Cart」；
2. 打开聚合结账页，等 ``Add to library`` 出现作为就绪信号；
3. 复用上游零元护栏确认总价确实为 0；
4. 只有页面上真的出现可见挑战面板时才去解题；
5. 点击提交，以订单历史为准核账（页面信号只当线索）。

开关 ``EPIC_AGGREGATE_CLAIM`` 默认关闭。任何一步失败都只记录日志并返回空集合，
由调用方退化回逐条领取，因此这条路径不会影响本周的领取。
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import suppress

from hcaptcha_challenger.agent import AgentV
from loguru import logger
from models import PromotionGame
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from settings import settings

URL_AGGREGATED_CHECKOUT = "https://store.epicgames.com/purchase?{}#/"
URL_ORDER_HISTORY = "https://www.epicgames.com/account/v2/payment/ajaxGetOrderHistory"
READY_SELECTOR = 'button:has-text("Add to library")'

# 与逐条流程保持一致的判定表：命中 OWNED 视为已拥有，只有 CLAIM 才是可领。
CLAIM_BUTTON_MARKERS = ("GET", "ADD TO CART", "获取", "加入购物车")
OWNED_BUTTON_MARKERS = (
    "IN LIBRARY",
    "OWNED",
    "ALREADY OWNED",
    "IN YOUR LIBRARY",
    "OWN THIS GAME",
    "VIEW IN LIBRARY",
    "GO TO LIBRARY",
    "已在库中",
    "已拥有",
)

READY_TIMEOUT_MS = 90_000
ORDER_TIMEOUT_MS = 120_000
POLL_INTERVAL_MS = 500
TRUE_VALUES = ("1", "true", "yes", "on")


def aggregate_claim_enabled() -> bool:
    return (os.getenv("EPIC_AGGREGATE_CLAIM") or "false").strip().lower() in TRUE_VALUES


def build_aggregated_checkout_url(promotions: list[PromotionGame]) -> str:
    offers = "&".join(f"offers=1-{promotion.namespace}-{promotion.id}" for promotion in promotions)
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
    text = ""
    with suppress(Exception):
        text = _normalized(await button.inner_text(timeout=2000))
    if await button.is_disabled():
        return f"{text} (disabled)"
    return text


def _is_claimable(button_text: str) -> bool:
    if any(marker in button_text for marker in OWNED_BUTTON_MARKERS):
        return False
    if "DISABLED" in button_text:
        return False
    return any(marker in button_text for marker in CLAIM_BUTTON_MARKERS)


async def collect_claimable(
    agent, page: Page, promotions: list[PromotionGame]
) -> list[PromotionGame]:
    claimable: list[PromotionGame] = []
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
        claimable.append(promotion)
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


async def _submit(page: Page, state: dict) -> bool:
    button = page.locator(READY_SELECTOR).first
    for strategy in ("click", "force-click", "dom-click"):
        try:
            if strategy == "click":
                await button.click(timeout=15000)
            elif strategy == "force-click":
                await button.click(timeout=15000, force=True)
            else:
                await button.evaluate("(element) => element.click()")
        except PlaywrightError as err:
            logger.warning(f"[agg] submit via '{strategy}' failed: {err}")
            continue
        logger.info(f"[agg] submitted the aggregated checkout via '{strategy}'")
        for _ in range(int(20000 / POLL_INTERVAL_MS)):
            if state.get("sent"):
                return True
            await page.wait_for_timeout(POLL_INTERVAL_MS)
    return bool(state.get("sent"))


async def _collect_confirm(state: dict, response) -> None:
    if "confirm-order" not in response.url:
        return
    if response.request.method != "POST":
        return
    state["sent"] = True
    state["status"] = response.status
    with suppress(Exception):
        state["body"] = (await response.text())[:400]


async def _load_order_history_rows(page: Page) -> list[dict]:
    """读订单历史第一页；刚提交的订单一定排在最前面，足够用来核账。"""

    with suppress(PlaywrightError):
        await page.goto(URL_ORDER_HISTORY, wait_until="domcontentloaded", timeout=20000)
    text = ""
    with suppress(Exception):
        text = await page.text_content("//pre", timeout=5000) or ""
    if not text:
        with suppress(Exception):
            text = await page.locator("body").inner_text(timeout=5000)
    try:
        payload = json.loads(text or "{}")
    except Exception:  # noqa: BLE001 - 页面不是 JSON（比如被重定向）就当作读不到
        return []
    orders = payload.get("orders")
    return orders if isinstance(orders, list) else []


async def _wait_for_claimed_orders(page: Page, candidates: list[PromotionGame]) -> set:
    wanted = {promotion.id for promotion in candidates}
    claimed: set = set()
    deadline = asyncio.get_running_loop().time() + ORDER_TIMEOUT_MS / 1000
    while asyncio.get_running_loop().time() < deadline:
        orders = await _load_order_history_rows(page)
        offer_ids = {item.get("offerId") for order in orders for item in order.get("items") or []}
        claimed = {offer_id for offer_id in wanted if offer_id in offer_ids}
        if len(claimed) == len(wanted):
            return claimed
        await page.wait_for_timeout(3000)
    return claimed


async def _fail(agent, page: Page, url: str, reason: str) -> set:
    logger.warning(f"[agg] {reason} - falling back to per-item checkout")
    with suppress(Exception):
        await agent._capture_purchase_debug(page, "aggregated_checkout_failed", url)
    return set()


async def claim_aggregated_batch(agent, page: Page, promotions: list[PromotionGame]) -> set:
    """尝试把多个免费 SKU 合成一次结账；返回已确认领取的 offerId 集合。"""

    if len(promotions) < 2:
        return set()

    claimable = await collect_claimable(agent, page, promotions)
    if len(claimable) < 2:
        logger.info("[agg] fewer than 2 claimable SKU(s) left; using the per-item flow")
        return set()

    url = build_aggregated_checkout_url(claimable)
    logger.info(
        "🧾 Aggregated claim: checking out {} free SKU(s) in a single order - {}",
        len(claimable),
        url,
    )

    state: dict = {}
    page.on("response", lambda response: asyncio.create_task(_collect_confirm(state, response)))

    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except PlaywrightError as err:
        return await _fail(agent, page, url, f"the aggregated checkout page did not load: {err}")

    if not await _wait_for_ready(page):
        return await _fail(agent, page, url, "the aggregated checkout page never became ready")

    try:
        await agent._assert_checkout_zero_total(page, url)
    except Exception as err:  # noqa: BLE001 - 护栏拒绝就退化回头部流程
        return await _fail(agent, page, url, f"zero-total guard rejected the checkout: {err}")

    if await agent._any_challenge_view_visible(page):
        solved = await agent._resolve_checkout_security_check(
            page, AgentV(page=page, agent_config=settings), url
        )
        if not solved:
            return await _fail(agent, page, url, "the checkout security check could not be solved")

    if not await _submit(page, state):
        return await _fail(agent, page, url, "the aggregated checkout was never submitted")

    status = state.get("status")
    if isinstance(status, int) and status >= 400:
        detail = state.get("body") or ""
        return await _fail(agent, page, url, f"confirm-order returned {status}: {detail}")

    claimed = await _wait_for_claimed_orders(page, claimable)
    if not claimed:
        return await _fail(
            agent, page, url, "the aggregated checkout never appeared in the order history"
        )
    if len(claimed) < len(claimable):
        missing = [promotion.url for promotion in claimable if promotion.id not in claimed]
        logger.warning(
            "[agg] only {}/{} SKU(s) were confirmed; left for the per-item flow: {}",
            len(claimed),
            len(claimable),
            missing,
        )

    logger.success(
        "🎉 Aggregated claim confirmed {}/{} SKU(s) in one order", len(claimed), len(claimable)
    )
    return claimed
