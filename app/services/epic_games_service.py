# -*- coding: utf-8 -*-
# Time       : 2022/1/16 0:25
# Author     : QIN2DIM
# GitHub     : https://github.com/QIN2DIM
# Description: 游戏商城控制句柄

import asyncio
import json
import re
import time
from contextlib import suppress
from json import JSONDecodeError
from typing import List

import httpx
from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Page
from playwright.async_api import TimeoutError, FrameLocator
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from tenacity import retry, retry_if_exception_type, stop_after_attempt

from extensions.hcaptcha_runtime import wait_for_challenge_signal
from models import OrderItem, Order
from models import PromotionGame
from services.epic_authorization_service import EpicManualActionRequiredError
from settings import settings, RUNTIME_DIR

try:
    from services.epic_mobile_service import append_mobile_promotions
except ImportError:  # pragma: no cover - 模块缺失时保持原有行为
    append_mobile_promotions = None

try:
    from services.epic_aggregated_service import (
        aggregate_claim_enabled,
        claim_aggregated_batch,
    )
except ImportError:  # pragma: no cover - 模块缺失时退化到逐条领取
    aggregate_claim_enabled = None
    claim_aggregated_batch = None

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"
URL_LOGIN = (
    f"https://www.epicgames.com/id/login?lang=en-US&noHostRedirect=true&redirectUrl={URL_CLAIM}"
)
URL_CART = "https://store.epicgames.com/en-US/cart"
URL_CART_SUCCESS = "https://store.epicgames.com/en-US/cart/success"


URL_PROMOTIONS = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
URL_PRODUCT_PAGE = "https://store.epicgames.com/en-US/p/"
URL_PRODUCT_BUNDLES = "https://store.epicgames.com/en-US/bundles/"
URL_ORDER_HISTORY = "https://www.epicgames.com/account/v2/payment/ajaxGetOrderHistory"
# checkout hCaptcha 失败后的退避（毫秒）：连续秒重试容易让 Epic 升级风控，
# 第 n 次失败等待 min(15s * n, 45s) 再继续。
CHECKOUT_CAPTCHA_BACKOFF_MS = 15000
CHECKOUT_CAPTCHA_BACKOFF_MAX_MS = 45000
PURCHASE_IFRAME_SELECTOR = (
    "//iframe[contains(@id, 'webPurchaseContainer') or contains(@src, 'purchase')]"
)
# 商品页购买按钮：新版商店用 sidebarBuyButton（data-testid 已不再出现），旧版用
# purchase-cta-button。后面几个按按钮文案兜底，兼顾英文、中文和 Add to Cart 流程。
PURCHASE_CTA_SELECTORS = (
    "//button[contains(@class, 'sidebarBuyButton')]",
    "//button[@data-testid='purchase-cta-button']",
    "//button[.//span[normalize-space(text())='Get']]",
    "//button[.//span[normalize-space(text())='Add to Cart']]",
    "//button[.//span[normalize-space(text())='In Library']]",
    "//button[.//span[normalize-space(text())='Owned']]",
    "//button[.//span[normalize-space(text())='获取']]",
    "//button[.//span[normalize-space(text())='加入购物车']]",
    "//button[.//span[normalize-space(text())='已在库中']]",
)
STRICT_OWNED_BUTTON_MARKERS = (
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
CHECKOUT_BUTTON_TEXTS = ("PLACE ORDER", "ADD TO LIBRARY")
CHECKOUT_BUTTON_PATTERN = re.compile(
    rf"^(?:{'|'.join(map(re.escape, CHECKOUT_BUTTON_TEXTS))})$", re.IGNORECASE
)
CHECKOUT_SUBMIT_SELECTOR = ", ".join(
    (
        'button:has-text("Place Order")',
        'button:has-text("Add to library")',
        '[role="button"]:has-text("Place Order")',
        '[role="button"]:has-text("Add to library")',
        'input[type="submit"][value*="Place Order" i]',
        'input[type="submit"][value*="Add to library" i]',
    )
)
CHECKOUT_TOTAL_PATTERN = re.compile(
    r"(?:ORDER\s+TOTAL|TOTAL\s+PRICE|YOU\s+PAY|"
    r"(?<!SUB)TOTAL(?!\s*(?:DISCOUNT|SAVINGS|TAX|VAT))|"
    r"应付(?:金额)?|总计|合计)"
    r"(?:\s*\([^)]{0,30}\))?\s*[:：]?\s*"
    r"(FREE|免费|"
    r"(?:[A-Z]{0,3}\s*[$€£¥₩₹₽₺₴₫₱฿]?\s*)"
    r"(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"(?:\s*[A-Z]{2,3})?)",
    re.IGNORECASE,
)
NONZERO_PRICE_PATTERN = re.compile(
    r"(?:[$€£¥₩₹₽₺₴₫₱฿]\s*(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"|(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*"
    r"(?:USD|EUR|GBP|CNY|RMB|JPY|KRW|CAD|AUD|HKD|TWD))",
    re.IGNORECASE,
)
FREE_GAME_RATE_LIMIT_MARKERS = (
    "YOUR ACCOUNT IS UNABLE TO DOWNLOAD ANY MORE FREE GAMES",
    "PLEASE WAIT 24 HOURS BEFORE TRYING TO REDEEM A FREE GAME AGAIN",
)
INSTANT_CHECKOUT_TIMEOUT_MS = 15 * 60 * 1000
RECONCILIATION_CHECKOUT_TIMEOUT_MS = 2 * 60 * 1000
PurchaseContainer = FrameLocator | Frame | Page


class EpicFreeGameRateLimitError(RuntimeError):
    pass


class EpicSessionExpiredError(RuntimeError):
    """Epic 账号会话已失效（账号层 auth 过期），需要重新登录。"""


class EpicUnsafeCheckoutError(RuntimeError):
    """Unattended checkout blocked to protect existing cart items or prevent paid charges."""


def _parse_price_amount(raw_number: str) -> float | None:
    cleaned = (raw_number or "").strip()
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) <= 2:
            cleaned = f"{parts[0]}.{parts[1]}"
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def _evaluate_checkout_total_safety(checkout_text: str) -> tuple[bool, str]:
    """Require an explicit visible zero total (or 'THIS IS FREE') before unattended submit."""
    normalized = " ".join((checkout_text or "").upper().split())
    if not normalized:
        return False, "checkout container text is empty; cannot verify a zero total"

    zero_matches: list[str] = []
    nonzero_matches: list[str] = []

    for match in CHECKOUT_TOTAL_PATTERN.finditer(normalized):
        token = (match.group(1) or "").strip()
        number_str = match.group(2)
        if token in {"FREE", "免费"}:
            zero_matches.append(match.group(0))
            continue
        amount = _parse_price_amount(number_str or "")
        if amount is None:
            continue
        if amount == 0.0:
            zero_matches.append(match.group(0))
        else:
            nonzero_matches.append(match.group(0))

    if nonzero_matches:
        return False, f"non-zero checkout total detected ({', '.join(nonzero_matches)})"

    if zero_matches:
        return True, f"verified visible zero total ({zero_matches[-1]})"

    if "THIS IS FREE" in normalized or "免费获取" in normalized:
        return True, "verified free instant checkout ('THIS IS FREE')"

    return False, "no visible zero total or free-checkout confirmation found before submit"


def _is_cart_card_free(card_text: str) -> bool:
    """Return True only when a cart offer card explicitly indicates a free item and no paid price."""
    normalized = " ".join((card_text or "").upper().split())
    if not normalized:
        return False

    has_nonzero_price = False
    for match in NONZERO_PRICE_PATTERN.finditer(normalized):
        amount = _parse_price_amount(match.group(1) or match.group(2) or "")
        if amount is not None and amount > 0.0:
            has_nonzero_price = True
            break

    has_free_label = bool(re.search(r"\bFREE\b", normalized)) or "免费" in normalized
    if has_free_label and not has_nonzero_price:
        return True

    # Handle cards rendered as "$0.00" without the word "Free"
    has_zero_price = any(
        _parse_price_amount(match.group(1) or match.group(2) or "") == 0.0
        for match in NONZERO_PRICE_PATTERN.finditer(normalized)
    )
    return has_zero_price and not has_nonzero_price


def _is_promotion_owned_in_orders(promotion: PromotionGame, orders: List[OrderItem]) -> bool:
    """Match an order item by offerId first, falling back to namespace only when offerId is absent."""
    if promotion.id:
        return any(item.offerId == promotion.id for item in orders)
    if promotion.namespace:
        return any(item.namespace == promotion.namespace for item in orders)
    return False


def get_promotions() -> List[PromotionGame]:
    """获取周免游戏数据"""

    def is_discount_game(prot: dict) -> bool | None:
        with suppress(KeyError, IndexError, TypeError):
            offers = prot["promotions"]["promotionalOffers"][0]["promotionalOffers"]
            for i, offer in enumerate(offers):
                if offer["discountSetting"]["discountPercentage"] == 0:
                    return True

    promotions: List[PromotionGame] = []

    resp = httpx.get(URL_PROMOTIONS, params={"local": "zh-CN"})

    try:
        data = resp.json()
    except JSONDecodeError as err:
        logger.error("Failed to get promotions", err=err)
        return []

    with suppress(Exception):
        cache_key = RUNTIME_DIR.joinpath("promotions.json")
        cache_key.parent.mkdir(parents=True, exist_ok=True)
        cache_key.write_text(json.dumps(data, indent=2, ensure_ascii=False))

    # Get store promotion data and <this week free> games
    for e in data["data"]["Catalog"]["searchStore"]["elements"]:
        if not is_discount_game(e):
            continue

        # -----------------------------------------------------------
        # 🟢 智能 URL 识别逻辑
        # -----------------------------------------------------------
        is_bundle = False
        if e.get("offerType") == "BUNDLE":
            is_bundle = True

        # 补充检测：分类和标题
        if not is_bundle:
            for cat in e.get("categories", []):
                if "bundle" in cat.get("path", "").lower():
                    is_bundle = True
                    break
        if not is_bundle and "Collection" in e.get("title", ""):
            is_bundle = True

        base_url = URL_PRODUCT_BUNDLES if is_bundle else URL_PRODUCT_PAGE

        try:
            if e.get('offerMappings'):
                slug = e['offerMappings'][0]['pageSlug']
                e["url"] = f"{base_url.rstrip('/')}/{slug}"
            elif e.get("productSlug"):
                e["url"] = f"{base_url.rstrip('/')}/{e['productSlug']}"
            else:
                e["url"] = f"{base_url.rstrip('/')}/{e.get('urlSlug', 'unknown')}"
        except (KeyError, IndexError):
            logger.info(f"Failed to get URL: {e}")
            continue

        logger.info(e["url"])
        promotions.append(PromotionGame(**e))

    return promotions


class EpicAgent:
    def __init__(self, page: Page):
        self.page = page
        self.epic_games = EpicGames(self.page)
        self._promotions: List[PromotionGame] = []
        self._ctx_cookies_is_available: bool = False
        self._orders: List[OrderItem] = []
        self._namespaces: List[str] = []
        self._cookies = None

    def _needs_privacy_policy_correction(self) -> bool:
        return "/id/login/correction/privacy-policy" in self.page.url

    def _needs_mfa_setup_prompt(self) -> bool:
        return "/id/login/mfa/add" in self.page.url

    @staticmethod
    def _privacy_policy_confirmation_message(current_url: str) -> str:
        return (
            "Epic account requires a manual privacy-policy confirmation. "
            "Please sign in once in a normal browser, complete the confirmation page, "
            f"and rerun the workflow. current_url={current_url}"
        )

    @staticmethod
    def _mfa_setup_prompt_message(current_url: str) -> str:
        return (
            "Epic account is showing the MFA setup prompt after login. "
            "Please sign in once in a normal browser, skip or finish that prompt, "
            f"and rerun the workflow. current_url={current_url}"
        )

    async def _get_login_status(self, timeout_ms: int = 30000) -> str | None:
        if self._needs_privacy_policy_correction() or self._needs_mfa_setup_prompt():
            return None

        try:
            return await self.page.locator("//egs-navigation").get_attribute(
                "isloggedin", timeout=timeout_ms
            )
        except PlaywrightTimeoutError:
            logger.warning(
                "Timed out while waiting for //egs-navigation on claim page | current_url='{}'",
                self.page.url,
            )
            return None

    async def _wait_for_claim_page_login_state(self, timeout_seconds: int = 45) -> str:
        deadline = time.monotonic() + timeout_seconds
        account_probe_at = time.monotonic() + 8
        account_probe_attempted = False

        while time.monotonic() < deadline:
            if self._needs_privacy_policy_correction():
                raise EpicManualActionRequiredError(
                    self._privacy_policy_confirmation_message(self.page.url)
                )

            if self._needs_mfa_setup_prompt():
                raise EpicManualActionRequiredError(self._mfa_setup_prompt_message(self.page.url))

            status = await self._get_login_status(timeout_ms=1500)
            if status in {"true", "false"}:
                return status

            if not account_probe_attempted and time.monotonic() >= account_probe_at:
                account_probe_attempted = True
                logger.warning(
                    "Epic navigation login marker did not appear; probing account session via order history."
                )
                if await self._has_account_session():
                    return "true"
                await self._goto_claim_page()

            await self.page.wait_for_timeout(500)

        if self._needs_mfa_setup_prompt():
            raise EpicManualActionRequiredError(self._mfa_setup_prompt_message(self.page.url))

        if await self._has_account_session():
            return "true"

        raise RuntimeError(
            "Could not determine Epic login state because //egs-navigation did not appear. "
            f"current_url={self.page.url}"
        )

    async def _goto_claim_page(self, attempts: int = 3) -> None:
        for attempt in range(1, attempts + 1):
            try:
                await self.page.goto(URL_CLAIM, wait_until="domcontentloaded", timeout=45000)
                return
            except (PlaywrightTimeoutError, PlaywrightError) as err:
                logger.warning(
                    "Claim page navigation timed out during collection ({}/{}) | current_url='{}' err={}",
                    attempt,
                    attempts,
                    self.page.url,
                    err,
                )
                with suppress(Exception):
                    await self.page.evaluate("window.stop()")

                if "store.epicgames.com" in self.page.url and "free-games" in self.page.url:
                    logger.warning(
                        "Continuing with partially loaded claim page during collection | current_url='{}'",
                        self.page.url,
                    )
                    return

                if attempt < attempts:
                    await self.page.wait_for_timeout(2000 * attempt)

        raise PlaywrightTimeoutError("Timed out navigating to Epic claim page")

    async def _load_order_history_payload(self) -> dict | None:
        try:
            await self.page.goto(URL_ORDER_HISTORY, wait_until="domcontentloaded", timeout=15000)
            text_content = ""
            with suppress(Exception):
                text_content = await self.page.text_content("//pre", timeout=5000) or ""
            if not text_content:
                text_content = await self.page.locator("body").inner_text(timeout=5000)
            data = json.loads(text_content or "{}")
            if not isinstance(data.get("orders"), list):
                raise RuntimeError("Epic order history payload did not contain an orders list")
            return data
        except Exception as err:
            logger.warning("Failed to load Epic order history session probe: {!r}", err)
            return None

    async def _has_account_session(self) -> bool:
        payload = await self._load_order_history_payload()
        if payload is None:
            return False
        logger.success("Epic account session verified via order history endpoint")
        return True

    async def _sync_order_history(self) -> bool:
        if self._orders:
            return True
        completed_orders: List[OrderItem] = []
        data = await self._load_order_history_payload()
        if data is None:
            self._orders = completed_orders
            return False

        try:
            for _order in data["orders"]:
                order = Order(**_order)
                if order.orderType != "PURCHASE":
                    continue
                for item in order.items:
                    if not item.namespace or len(item.namespace) != 32:
                        continue
                    completed_orders.append(item)
        except Exception as err:
            logger.warning(err)
            self._orders = []
            return False
        self._orders = completed_orders
        return True

    async def refresh_order_namespaces(self) -> set[str]:
        self._orders = []
        self._namespaces = []
        if not await self._sync_order_history():
            raise RuntimeError("Failed to load Epic order history")
        self._namespaces = [order.namespace for order in self._orders]
        return set(self._namespaces)

    async def _check_orders(self):
        # 订单历史接口是唯一可信的会话探针：商店页 egs-navigation@isloggedin 由 refresh token
        # 在每次页面加载时自动续期，账号层 auth（8h/24h）过期后它依然是 "true"。原本这里不检查
        # 探测结果，一旦拿到的是登录页 HTML 就会被当成"一条拥有记录都没有"，于是已拥有的周免
        # 被重新点一遍 Get，每次都重定向到 /id/login/switch-account，整轮空转十几分钟才在
        # 收尾复核时失败。探测失败就直接失败，并且把现场证据落盘。
        if not await self._sync_order_history():
            with suppress(Exception):
                await self.epic_games._capture_purchase_debug(
                    self.page, "session_probe_failed", URL_ORDER_HISTORY
                )
            raise EpicSessionExpiredError(
                "Epic 会话已失效：订单历史接口没有返回有效 JSON（通常是被重定向到登录页），"
                "商店页的 isloggedin 标志不可信。请检查 EPIC_EMAIL / EPIC_PASSWORD 是否正确，"
                f"或先手动登录一次。current_url={self.page.url}"
            )

        self._namespaces = self._namespaces or [order.namespace for order in self._orders]
        all_promotions = get_promotions()
        claimed_promotions = [
            p for p in all_promotions if _is_promotion_owned_in_orders(p, self._orders)
        ]
        self._promotions = [
            p for p in all_promotions if not _is_promotion_owned_in_orders(p, self._orders)
        ]

        for promotion in claimed_promotions:
            logger.success(
                f"Game already claimed previously - title='{promotion.title}' url='{promotion.url}'"
            )

        # 移动端限免（Android / iOS）默认关闭；开启时把当期限免追加进待领列表。
        # 必须在这里追加而不是 collect_weekly_games()：PC 限免全部已拥有时，
        # collect_epic_games() 会在调用 collect_weekly_games() 之前提前返回。
        if append_mobile_promotions is not None:
            self._promotions = await append_mobile_promotions(
                self.page,
                self._promotions,
                product_url_prefix=URL_PRODUCT_PAGE,
                exclude_offer_ids={item.offerId for item in self._orders},
            )

    async def _should_ignore_task(self) -> bool:
        self._ctx_cookies_is_available = False
        await self._goto_claim_page()

        if self._needs_privacy_policy_correction():
            raise EpicManualActionRequiredError(
                self._privacy_policy_confirmation_message(self.page.url)
            )

        status = await self._wait_for_claim_page_login_state()
        if status == "false":
            logger.error("❌ context cookies is not available")
            return False
        self._ctx_cookies_is_available = True
        await self._check_orders()
        if not self._promotions:
            return True
        return False

    async def collect_epic_games(self):
        if await self._should_ignore_task():
            logger.success("All week-free games are already in the library")
            return

        if not self._ctx_cookies_is_available:
            raise RuntimeError("Epic Games session cookies are unavailable after authentication")

        if not self._promotions:
            await self._check_orders()

        if not self._promotions:
            logger.success("All week-free games are already in the library")
            return

        for p in self._promotions:
            pj = json.dumps({"title": p.title, "url": p.url}, indent=2, ensure_ascii=False)
            logger.debug(f"Discover promotion \n{pj}")

        if self._promotions:
            try:
                await self.epic_games.collect_weekly_games(self._promotions)
            except Exception as e:
                logger.error(
                    "Weekly free games collection failed | error_type={} | detail={}",
                    type(e).__name__,
                    e,
                )
                raise

        logger.debug("All tasks in the workflow have been completed")


class EpicGames:
    def __init__(self, page: Page):
        self.page = page
        self._promotions: List[PromotionGame] = []

    @staticmethod
    async def _locator_visible_text(locator, timeout: int | None = None) -> str:
        with suppress(Exception):
            options = {} if timeout is None else {"timeout": timeout}
            return " ".join(((await locator.inner_text(**options)) or "").upper().split())
        return ""

    @staticmethod
    async def _page_text(page: Page, timeout: int | None = None) -> str:
        return await EpicGames._locator_visible_text(page.locator("body"), timeout=timeout)

    @staticmethod
    async def _frame_texts(page: Page, timeout: int | None = None) -> list[str]:
        texts: list[str] = []
        options = {} if timeout is None else {"timeout": timeout}
        for frame in page.frames:
            with suppress(Exception):
                body = frame.locator("body")
                text = await body.inner_text(**options)
                if text:
                    texts.append(" ".join(text.upper().split()))
        return texts

    @staticmethod
    async def _combined_text(
        page: Page, timeout: int | None = None, frame_timeout: int | None = None
    ) -> str:
        chunks = [await EpicGames._page_text(page, timeout=timeout)]
        chunks.extend(
            await EpicGames._frame_texts(
                page, timeout=frame_timeout if frame_timeout is not None else timeout
            )
        )
        return "\n".join(filter(None, chunks))

    @staticmethod
    async def _find_purchase_cta(page: Page, timeout_ms: int = 0):
        """返回第一个可见的商品页购买按钮；timeout_ms > 0 时轮询所有候选选择器等待渲染。"""
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000
        while True:
            for selector in PURCHASE_CTA_SELECTORS:
                candidates = page.locator(selector)
                with suppress(Exception):
                    for index in range(min(await candidates.count(), 5)):
                        candidate = candidates.nth(index)
                        if await candidate.is_visible():
                            logger.debug(
                                "Purchase CTA located | selector='{}' index={}", selector, index
                            )
                            return candidate
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            await page.wait_for_timeout(min(400, remaining_ms))
        return page.locator(PURCHASE_CTA_SELECTORS[0]).first

    @staticmethod
    async def _purchase_button_text(page: Page) -> str:
        with suppress(Exception):
            purchase_btn = await EpicGames._find_purchase_cta(page)
            if await purchase_btn.is_visible():
                return ((await purchase_btn.text_content()) or "").strip().upper()
        return ""

    @staticmethod
    async def _purchase_frame_text(page: Page) -> str:
        with suppress(Exception):
            purchase_frame_body = page.frame_locator(PURCHASE_IFRAME_SELECTOR).first.locator("body")
            frame_text = await purchase_frame_body.inner_text()
            if frame_text:
                return " ".join(frame_text.upper().split())
        return ""

    @staticmethod
    async def _visible_hcaptcha_frame_urls(
        page: Page, min_width: int = 160, min_height: int = 40
    ) -> list[str]:
        urls: list[str] = []

        for frame in page.frames:
            frame_url = (frame.url or "").lower()
            if "hcaptcha" not in frame_url:
                continue

            with suppress(Exception):
                frame_element = await frame.frame_element()
                frame_box = await frame_element.evaluate(
                    """
                    (element) => {
                      const rect = element.getBoundingClientRect();
                      const style = window.getComputedStyle(element);
                      return {
                        width: rect.width,
                        height: rect.height,
                        visible:
                          rect.width > 0 &&
                          rect.height > 0 &&
                          style.visibility !== 'hidden' &&
                          style.display !== 'none' &&
                          style.opacity !== '0'
                      };
                    }
                    """
                )
                if (
                    isinstance(frame_box, dict)
                    and frame_box.get("visible")
                    and frame_box.get("width", 0) >= min_width
                    and frame_box.get("height", 0) >= min_height
                ):
                    urls.append(frame.url)

        return urls

    @staticmethod
    async def _visible_hcaptcha_challenge_frame_urls(page: Page) -> list[str]:
        # 只统计"挑战尺寸"的 hCaptcha iframe：命中时约 300x74 的勾选框控件不算题面。
        return await EpicGames._visible_hcaptcha_frame_urls(page, min_width=250, min_height=200)

    @staticmethod
    async def _checkout_submit_visible(page: Page) -> bool:
        # 提交按钮（"Add to library"/"Place Order"）位于 webPurchaseContainer iframe 内，
        # page.locator() 在顶层文档里找不到它，需要逐 frame 检查。
        for frame in page.frames:
            with suppress(Exception):
                if await frame.locator(CHECKOUT_SUBMIT_SELECTOR).first.is_visible():
                    return True
        return False

    @staticmethod
    async def _any_challenge_view_visible(page: Page) -> bool:
        # 只有"可见的 challenge-view 且其中 <img> 可见"才说明题面已渲染；空容器不代表有题。
        for frame in page.frames:
            with suppress(Exception):
                view = frame.locator("//div[@class='challenge-view']").first
                if not await view.is_visible():
                    continue
                image = frame.locator("//div[@class='challenge-view']//img").first
                if await image.is_visible():
                    return True
        return False

    @staticmethod
    async def _is_locator_visible(locator) -> bool:
        with suppress(Exception):
            return await locator.first.is_visible()
        return False

    @staticmethod
    async def _is_free_game_rate_limited(page: Page) -> bool:
        for frame in getattr(page, "frames", []):
            with suppress(Exception):
                body_text = await frame.locator("body").inner_text(timeout=500)
                normalized = " ".join(body_text.upper().split())
                if all(marker in normalized for marker in FREE_GAME_RATE_LIMIT_MARKERS):
                    return True
        return False

    @staticmethod
    async def _raise_if_free_game_rate_limited(page: Page, url: str) -> None:
        if not await EpicGames._is_free_game_rate_limited(page):
            return

        await EpicGames._capture_purchase_debug(page, "free_game_rate_limited", url)
        raise EpicFreeGameRateLimitError(
            "Epic blocked additional free-game redemptions for this account; "
            "wait 24 hours before trying again"
        )

    @staticmethod
    async def _click_visible_continue_button(page: Page) -> bool:
        candidates = [
            page.get_by_role("button", name="Continue"),
            page.locator(
                "//button[normalize-space(.)='Continue' or .//span[normalize-space(.)='Continue']]"
            ),
        ]

        for locator in candidates:
            with suppress(Exception):
                count = await locator.count()
                for index in range(count - 1, -1, -1):
                    button = locator.nth(index)
                    if not await button.is_visible():
                        continue
                    try:
                        await button.click(timeout=2000, force=True)
                        return True
                    except Exception:
                        with suppress(Exception):
                            await button.evaluate("(element) => element.click()")
                            return True

        with suppress(Exception):
            clicked = await page.evaluate(
                """
                () => {
                  const isVisible = (element) => {
                    const rect = element.getBoundingClientRect();
                    const style = window.getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0 &&
                      style.visibility !== 'hidden' &&
                      style.display !== 'none';
                  };

                  const candidates = Array.from(document.querySelectorAll('button'))
                    .filter((button) => (button.innerText || '').trim() === 'Continue')
                    .filter(isVisible);

                  const button = candidates.at(-1);
                  if (!button) {
                    return false;
                  }

                  button.click();
                  return true;
                }
                """
            )
            if clicked:
                return True

        with suppress(Exception):
            clicked = await page.evaluate(
                """
                () => {
                  const normalize = (value) => (value || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                  const isVisible = (element) => {
                    const rect = element.getBoundingClientRect();
                    const style = window.getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0 &&
                      style.visibility !== 'hidden' &&
                      style.display !== 'none' &&
                      style.opacity !== '0';
                  };

                  const modalMarkers = [
                    'DEVICE NOT SUPPORTED',
                    'NOT COMPATIBLE WITH YOUR CURRENT DEVICE'
                  ];
                  const containerSelectors = [
                    '[role="dialog"]',
                    'dialog',
                    '[aria-modal="true"]',
                    '[data-testid*="modal"]',
                    '[class*="modal"]',
                    '[class*="Modal"]',
                    '[class*="overlay"]',
                    '[class*="Overlay"]'
                  ];

                  const containers = [];
                  for (const selector of containerSelectors) {
                    for (const element of document.querySelectorAll(selector)) {
                      if (containers.includes(element) || !isVisible(element)) {
                        continue;
                      }
                      const text = normalize(element.innerText);
                      if (modalMarkers.some((marker) => text.includes(marker))) {
                        containers.push(element);
                      }
                    }
                  }

                  const visibleButtons = [];
                  for (const container of containers) {
                    for (const button of container.querySelectorAll('button')) {
                      if (isVisible(button)) {
                        visibleButtons.push(button);
                      }
                    }
                  }

                  let continueButton = null;
                  for (let index = visibleButtons.length - 1; index >= 0; index -= 1) {
                    const button = visibleButtons[index];
                    if (normalize(button.innerText).includes('CONTINUE')) {
                      continueButton = button;
                      break;
                    }
                  }
                  const fallbackButton =
                    visibleButtons.length > 0 ? visibleButtons[visibleButtons.length - 1] : null;
                  const button = continueButton || fallbackButton;

                  if (!button) {
                    return false;
                  }

                  button.click();
                  return true;
                }
                """
            )
            if clicked:
                return True

        return False

    @staticmethod
    async def _device_not_supported_marker_present(
        page: Page, timeout: int = 500, frame_timeout: int = 300
    ) -> bool:
        try:
            combined_text = await EpicGames._combined_text(
                page, timeout=timeout, frame_timeout=frame_timeout
            )
        except Exception:
            return False

        markers = ("DEVICE NOT SUPPORTED", "NOT COMPATIBLE WITH YOUR CURRENT DEVICE")
        return any(marker in combined_text for marker in markers)

    @staticmethod
    async def _claim_state_reason(page: Page, url: str) -> str | None:
        button_claim_markers = [
            "IN LIBRARY",
            "OWNED",
            "IN YOUR LIBRARY",
            "ALREADY OWNED",
            "VIEW IN LIBRARY",
            "GO TO LIBRARY",
        ]

        if URL_CART_SUCCESS in page.url:
            return "cart success URL"

        combined_text = await EpicGames._combined_text(page)
        button_text = await EpicGames._purchase_button_text(page)

        visible_order_confirmation = [
            page.get_by_text("Thanks for your order", exact=False),
            page.get_by_text("Thank you for your order", exact=False),
        ]
        visible_order_supporting = [
            page.get_by_text("Order number", exact=False),
            page.get_by_text("Ready to install your product", exact=False),
            page.get_by_text("Continue browsing", exact=False),
            page.get_by_text("Download launcher", exact=False),
        ]

        if any(
            [await EpicGames._is_locator_visible(locator) for locator in visible_order_confirmation]
        ) and any(
            [await EpicGames._is_locator_visible(locator) for locator in visible_order_supporting]
        ):
            return "visible checkout order confirmation modal"

        order_popup_markers = [
            ("THANK YOU FOR YOUR ORDER", "ORDER NUMBER"),
            ("THANK YOU FOR YOUR ORDER", "READY TO INSTALL YOUR PRODUCT"),
            ("THANKS FOR YOUR ORDER", "ORDER NUMBER"),
            ("THANKS FOR YOUR ORDER", "READY TO INSTALL YOUR PRODUCT"),
        ]
        page_claim_markers = [
            "ORDER CONFIRMED",
            "IN LIBRARY",
            "IN YOUR LIBRARY",
            "VIEW IN LIBRARY",
            "GO TO LIBRARY",
        ]

        for marker in button_claim_markers:
            if marker in button_text:
                return f"purchase button marker '{marker}'"

        for primary_marker, secondary_marker in order_popup_markers:
            if primary_marker in combined_text and secondary_marker in combined_text:
                return (
                    f"checkout order confirmation markers '{primary_marker}' + '{secondary_marker}'"
                )

        for marker in page_claim_markers:
            if marker in combined_text:
                return f"page/frame marker '{marker}'"

        if "GET" == button_text and "DEVICE NOT SUPPORTED" in combined_text:
            logger.warning(
                f"Page still shows Get and device modal text; claim is not complete - {url=}"
            )

        return None

    @staticmethod
    async def _is_claimed_state(page: Page, url: str) -> bool:
        reason = await EpicGames._claim_state_reason(page, url)
        if reason:
            logger.success(f"Game already claimed / in library ({reason}) - {url=}")
            return True

        return False

    @staticmethod
    async def _capture_purchase_debug(page: Page, reason: str, url: str):
        stamp = int(time.time())
        target = RUNTIME_DIR.joinpath("purchase_debug")
        target.mkdir(parents=True, exist_ok=True)
        safe_reason = reason.lower().replace(" ", "_")
        try:
            await page.screenshot(
                path=target.joinpath(f"{safe_reason}-{stamp}.png"), full_page=True, timeout=5000
            )
        except Exception as err:
            logger.warning(
                "Purchase debug screenshot unavailable | reason={} | error_type={}",
                reason,
                type(err).__name__,
            )
        else:
            logger.info(f"Saved purchase debug screenshot - reason={reason} url={url}")
        with suppress(Exception):
            page_text = await page.locator("body").text_content(timeout=1500)
            frame_texts = []
            for index, frame in enumerate(page.frames):
                frame_url = (frame.url or "").split("?", 1)[0].split("#", 1)[0]
                frame_body = ""
                candidate_summaries = []
                probe_errors = []
                try:
                    frame_body = (await frame.locator("body").inner_text(timeout=1000)) or ""
                except Exception as err:
                    probe_errors.append(f"body={type(err).__name__}: {err}")
                try:
                    candidates = frame.get_by_text(CHECKOUT_BUTTON_PATTERN)
                    for candidate_index in range(min(await candidates.count(), 10)):
                        candidate = candidates.nth(candidate_index)
                        if await candidate.is_visible():
                            text = (await candidate.text_content(timeout=300)) or ""
                            candidate_summaries.append(" ".join(text.split())[:200])
                except Exception as err:
                    probe_errors.append(f"actions={type(err).__name__}: {err}")
                frame_texts.append(
                    "\n".join(
                        (
                            f"FRAME_INDEX: {index}",
                            f"FRAME_URL: {frame_url}",
                            f"VISIBLE_ACTIONS: {candidate_summaries}",
                            f"PROBE_ERRORS: {probe_errors}",
                            frame_body,
                        )
                    )
                )
            target.joinpath(f"{safe_reason}-{stamp}.txt").write_text(
                (
                    f"URL: {page.url}\nSOURCE_URL: {url}\n\n"
                    f"[MAIN PAGE]\n{page_text or ''}\n\n"
                    f"[FRAMES]\n" + "\n\n--- FRAME ---\n".join(frame_texts)
                ),
                encoding="utf-8",
            )
            # 选择器失效时，光看文本摘要很难判断真实结构，这里再存一份 HTML。
            target.joinpath(f"{safe_reason}-{stamp}.html").write_text(
                await page.content(), encoding="utf-8"
            )

    @staticmethod
    async def _goto_product_page(page: Page, url: str, title: str, attempts: int = 3) -> bool:
        for attempt in range(1, attempts + 1):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                with suppress(Exception):
                    await page.wait_for_load_state("networkidle", timeout=8000)
                return True
            except TimeoutError as err:
                logger.warning(
                    "Product page navigation timed out ({}/{}) - title='{}' url='{}' err={}",
                    attempt,
                    attempts,
                    title,
                    url,
                    err,
                )
                with suppress(Exception):
                    await page.evaluate("window.stop()")

                if url.rstrip("/") in page.url.rstrip("/"):
                    purchase_btn = await EpicGames._find_purchase_cta(page)
                    body_text = ""
                    with suppress(Exception):
                        body_text = await page.locator("body").text_content(timeout=2000) or ""
                    if await EpicGames._is_locator_visible(purchase_btn) or body_text:
                        logger.warning(
                            "Continuing with partially loaded product page - title='{}' url='{}'",
                            title,
                            url,
                        )
                        return True

                if attempt < attempts:
                    await page.wait_for_timeout(2000 * attempt)
                    continue

        await EpicGames._capture_purchase_debug(page, "navigation_failed", url)
        return False

    @staticmethod
    async def _is_device_not_supported_visible(page: Page) -> bool:
        return await EpicGames._device_not_supported_marker_present(page)

    @staticmethod
    async def _has_purchase_progress(page: Page, url: str) -> bool:
        if URL_CART_SUCCESS in page.url:
            return True

        if await EpicGames._is_claimed_state(page, url):
            return True

        if await EpicGames._is_checkout_security_check_visible(page):
            return True

        purchase_iframes = page.locator(PURCHASE_IFRAME_SELECTOR)
        with suppress(Exception):
            iframe_count = await purchase_iframes.count()
            for index in range(iframe_count - 1, -1, -1):
                if await purchase_iframes.nth(index).is_visible():
                    return True

        with suppress(Exception):
            button_text = await EpicGames._purchase_button_text(page)
            if any(marker in button_text for marker in ("IN CART", "VIEW IN CART", "CHECK OUT")):
                return True

        for frame_text in await EpicGames._frame_texts(page):
            if EpicGames._looks_like_checkout_frame(frame_text):
                return True

        return False

    @staticmethod
    def _looks_like_checkout_frame(text: str) -> bool:
        normalized = " ".join((text or "").upper().split())
        if not normalized:
            return False

        checkout_markers = (
            ("CHECKOUT", "PLACE ORDER"),
            ("CHECKOUT", "ADD TO LIBRARY"),
            ("THIS IS FREE", "ADD TO LIBRARY"),
            ("ADD IT TO YOUR LIBRARY", "ADD TO LIBRARY"),
            ("REVIEW AND PLACE ORDER", "ORDER SUMMARY"),
            ("VERIFY YOUR INFORMATION", "ORDER SUMMARY"),
        )
        return any(all(marker in normalized for marker in markers) for markers in checkout_markers)

    @staticmethod
    async def _click_by_coordinates(page: Page, locator) -> None:
        box = await locator.bounding_box(timeout=2000)
        if not box:
            raise RuntimeError("button bounding box is unavailable")
        await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)

    async def _click_purchase_button(self, page: Page, purchase_btn, url: str) -> bool:
        with suppress(Exception):
            await purchase_btn.scroll_into_view_if_needed(timeout=2000)

        click_attempts = (
            ("standard", lambda: purchase_btn.click(timeout=5000, no_wait_after=True)),
            ("dispatch", lambda: purchase_btn.dispatch_event("click")),
            ("dom", lambda: purchase_btn.evaluate("(button) => button.click()")),
            ("coordinate", lambda: self._click_by_coordinates(page, purchase_btn)),
            ("force", lambda: purchase_btn.click(force=True, timeout=5000, no_wait_after=True)),
        )

        for name, action in click_attempts:
            device_modal_visible = await EpicGames._is_device_not_supported_visible(page)
            if device_modal_visible:
                logger.warning(
                    "Device not supported modal blocking purchase click - dismissing before {} attempt - {}",
                    name,
                    url,
                )
                await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)

            # A timed-out click or modal dismissal may already have opened checkout.
            # Do not submit Get again and replace an in-flight checkout iframe.
            if (name != "standard" or device_modal_visible) and await self._has_purchase_progress(
                page, url
            ):
                logger.debug("Purchase already progressing before {} retry - {}", name, url)
                return True

            try:
                await asyncio.wait_for(action(), timeout=7000)
            except Exception as err:
                logger.warning("Purchase button {} click failed - {} err={!r}", name, url, err)
                continue

            await page.wait_for_timeout(2500)

            if await EpicGames._is_device_not_supported_visible(page):
                logger.warning(
                    "Device not supported modal appeared after {} click - dismissing - {}",
                    name,
                    url,
                )
                await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)
                await page.wait_for_timeout(1500)

            if await self._has_purchase_progress(page, url):
                logger.debug("Purchase button {} click produced progress - {}", name, url)
                return True

            logger.debug(
                "Purchase button {} click returned without visible progress - {}", name, url
            )

        if await EpicGames._device_not_supported_marker_present(
            page, timeout=1500, frame_timeout=800
        ):
            logger.warning(
                "Purchase button click made no progress because device modal is still blocking - {}",
                url,
            )
            await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)
            await page.wait_for_timeout(1500)
            if await self._has_purchase_progress(page, url):
                logger.debug("Device modal dismissal restored claim progress - {}", url)
                return True

        await self._capture_purchase_debug(page, "click_no_effect", url)
        return False

    @staticmethod
    async def _handle_device_not_supported_modal(
        page: Page, url: str, timeout_ms: int = 8000
    ) -> bool:
        elapsed = 0
        captured = False

        while elapsed < timeout_ms:
            if await EpicGames._device_not_supported_marker_present(page):
                logger.warning(
                    f"Device not supported modal detected - attempting to continue. {url=}"
                )
                if not captured:
                    await EpicGames._capture_purchase_debug(page, "device_not_supported", url)
                    captured = True

                try:
                    if await EpicGames._click_visible_continue_button(page):
                        await page.wait_for_timeout(2000)
                        if not await EpicGames._device_not_supported_marker_present(
                            page, timeout=1200, frame_timeout=800
                        ):
                            logger.success("Dismissed device not supported modal")
                            return True

                        logger.warning(
                            "Device not supported modal is still visible after clicking Continue"
                        )
                    else:
                        logger.debug(
                            "Device modal is visible but its Continue button is not clickable yet"
                        )
                except Exception as err:
                    logger.warning(f"Failed to dismiss device not supported modal: {err}")
                    await EpicGames._capture_purchase_debug(
                        page, "device_not_supported_click_failed", url
                    )

            await page.wait_for_timeout(500)
            elapsed += 500

        if captured:
            logger.warning(f"Device not supported modal did not clear before timeout - {url=}")
            await EpicGames._capture_purchase_debug(page, "device_not_supported_timeout", url)

        return False

    @staticmethod
    async def _log_purchase_button_context(page: Page, purchase_btn, url: str):
        btn_text = ""
        with suppress(Exception):
            btn_text = ((await purchase_btn.text_content(timeout=1000)) or "").strip()

        disabled = None
        with suppress(Exception):
            disabled = await purchase_btn.get_attribute("disabled", timeout=1000)

        aria_disabled = None
        with suppress(Exception):
            aria_disabled = await purchase_btn.get_attribute("aria-disabled", timeout=1000)

        btn_class = None
        with suppress(Exception):
            btn_class = await purchase_btn.get_attribute("class", timeout=1000)

        btn_testid = None
        with suppress(Exception):
            btn_testid = await purchase_btn.get_attribute("data-testid", timeout=1000)

        container_text = ""

        with suppress(Exception):
            container = purchase_btn.locator(
                "xpath=ancestor::*[self::section or self::aside or self::div][1]"
            )
            container_text = ((await container.text_content(timeout=1000)) or "").strip()
            container_text = " ".join(container_text.split())[:800]

        logger.debug(
            (
                "Purchase button context | url={} | text='{}' | disabled={} | "
                "aria-disabled={} | testid={} | class={} | container='{}'"
            ),
            url,
            btn_text,
            disabled,
            aria_disabled,
            btn_testid,
            btn_class,
            container_text,
        )
        return btn_text, container_text, disabled, aria_disabled

    @staticmethod
    async def _ordered_checkout_containers(page: Page) -> list[PurchaseContainer]:
        structural_frames: list[PurchaseContainer] = []
        purchase_frames: list[PurchaseContainer] = []
        fallback_frames: list[PurchaseContainer] = []

        # Resolve Epic's outer purchase iframe before relying on frame enumeration
        # and URL/text heuristics that can be crowded by hCaptcha frames.
        with suppress(Exception):
            purchase_iframes = page.locator(PURCHASE_IFRAME_SELECTOR)
            for index in range(await purchase_iframes.count() - 1, -1, -1):
                structural_frames.append(page.frame_locator(PURCHASE_IFRAME_SELECTOR).nth(index))

        for frame in reversed(page.frames):
            if frame == page.main_frame:
                continue
            frame_url = (frame.url or "").lower()
            if any(marker in frame_url for marker in ("purchase", "checkout", "payment", "order")):
                purchase_frames.append(frame)
            else:
                fallback_frames.append(frame)

        return [*structural_frames, *purchase_frames, *fallback_frames, page]

    @staticmethod
    async def _visible_checkout_submit(container: PurchaseContainer, timeout_ms: int):
        candidate_groups = []
        with suppress(Exception):
            candidate_groups.append(container.locator(CHECKOUT_SUBMIT_SELECTOR))
        with suppress(Exception):
            candidate_groups.append(container.get_by_text(CHECKOUT_BUTTON_PATTERN))

        for candidates in candidate_groups:
            for index in range(min(await candidates.count(), 10)):
                candidate = candidates.nth(index)
                if not await candidate.is_visible():
                    continue

                action = candidate
                with suppress(Exception):
                    clickable = candidate.locator(
                        "xpath=ancestor-or-self::*[self::button or self::input or "
                        "@role='button' or @tabindex][1]"
                    )
                    if await clickable.count() and await clickable.first.is_visible():
                        action = clickable.first

                text = (
                    await candidate.text_content(timeout=min(max(timeout_ms, 1), 300))
                    or await action.get_attribute("value", timeout=min(max(timeout_ms, 1), 300))
                    or ""
                )
                return action, " ".join(text.upper().split()) or "CHECKOUT SUBMIT"
        return None

    @staticmethod
    async def _agree_license(page: Page):
        logger.debug("Agree license")
        with suppress(TimeoutError):
            await page.click("//label[@for='agree']", timeout=4000)
            accept = page.locator("//button//span[text()='Accept']")
            if await accept.is_enabled():
                await accept.click()

    @staticmethod
    async def _active_purchase_container(
        page: Page,
        place_order_timeout: int = 15000,
        confirm_timeout: int = 5000,
        *,
        log_missing: bool = True,
    ):
        logger.debug("Looking for checkout submit button...")
        timeout_ms = max(place_order_timeout, confirm_timeout, 1)
        deadline = time.monotonic() + timeout_ms / 1000

        while time.monotonic() < deadline:
            containers = await EpicGames._ordered_checkout_containers(page)
            for index, container in enumerate(containers):
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms <= 0:
                    break

                try:
                    submit = await EpicGames._visible_checkout_submit(container, remaining_ms)
                    if submit is not None:
                        checkout_btn, button_text = submit
                        frame_url = getattr(container, "url", "") or "structural-checkout-frame"
                        logger.debug(
                            "✅ Found '{}' button in checkout container url='{}'",
                            button_text,
                            frame_url,
                        )
                        return container, checkout_btn

                    remaining_containers = max(len(containers) - index, 1)
                    probe_timeout = min(200, max(1, remaining_ms // remaining_containers))
                    body_text = await container.locator("body").inner_text(timeout=probe_timeout)
                    frame_url = getattr(container, "url", "") or ""
                    looks_checkout = EpicGames._looks_like_checkout_frame(body_text)
                    url_hint = any(
                        marker in frame_url.lower()
                        for marker in ("purchase", "checkout", "payment")
                    )
                    if not looks_checkout and not url_hint:
                        continue

                    remaining_ms = int((deadline - time.monotonic()) * 1000)
                    if remaining_ms <= 0:
                        break
                    confirm_btn = container.locator(
                        "//button[contains(@class, 'payment-confirm__btn')]"
                    ).first
                    if await confirm_btn.is_visible():
                        logger.debug(
                            "✅ Found payment confirm button in checkout container url='{}'",
                            frame_url,
                        )
                        return container, confirm_btn
                except Exception:
                    continue

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            await page.wait_for_timeout(min(250, remaining_ms))

        log = logger.warning if log_missing else logger.debug
        log("Primary buttons not found in checkout containers.")
        raise AssertionError("Could not find checkout submit button in checkout containers")

    @staticmethod
    async def _uk_confirm_order(wpc: PurchaseContainer):
        logger.debug("UK confirm order")
        with suppress(TimeoutError):
            accept = wpc.locator("//button[contains(@class, 'payment-confirm__btn')]")
            if await accept.is_enabled(timeout=5000):
                await accept.click()
                return True

    @staticmethod
    async def _has_disabled_payment_state(payment_btn) -> bool:
        disabled = await payment_btn.get_attribute("disabled")
        aria_disabled = await payment_btn.get_attribute("aria-disabled")
        class_name = (await payment_btn.get_attribute("class") or "").lower()

        return (
            disabled is not None
            or aria_disabled == "true"
            or "payment-btn--disabled" in class_name
            or "disabled" in class_name.split()
        )

    @staticmethod
    async def _visible_talon_overlay_id(page: Page) -> str | None:
        overlay = page.locator(
            "//*[contains(@id, 'talon_container') or contains(@class, 'talon_container')]"
        )
        count = await overlay.count()

        for index in range(count - 1, -1, -1):
            candidate = overlay.nth(index)
            with suppress(Exception):
                if not await candidate.is_visible():
                    continue
                overlay_id = await candidate.get_attribute("id")
                if overlay_id:
                    return overlay_id
                return "talon_overlay"

        return None

    async def _wait_for_checkout_ready(
        self, page: Page, url: str, timeout_ms: int = 15000
    ) -> tuple[PurchaseContainer, object] | None:
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000

        while time.monotonic() < deadline:
            if await self._is_checkout_security_check_visible(page):
                logger.debug(f"Checkout readiness interrupted by security check. {url=}")
                return None

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            try:
                payload = await self._active_purchase_container(
                    page,
                    place_order_timeout=min(500, remaining_ms),
                    confirm_timeout=min(500, remaining_ms),
                    log_missing=False,
                )
            except AssertionError:
                remaining_ms = int((deadline - time.monotonic()) * 1000)
                if remaining_ms > 0:
                    await page.wait_for_timeout(min(500, remaining_ms))
                continue

            _wpc, payment_btn = payload
            overlay_id = await self._visible_talon_overlay_id(page)
            disabled_state = await self._has_disabled_payment_state(payment_btn)

            if not overlay_id and not disabled_state:
                return payload

            logger.debug(
                "Checkout container is visible but not ready yet. {} | overlay={} | button={}",
                url,
                overlay_id,
                await self._payment_button_state(payment_btn),
            )
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                await page.wait_for_timeout(min(750, remaining_ms))

        logger.debug(f"Checkout container never became ready before timeout. {url=}")
        return None

    async def _wait_for_purchase_state(self, page: Page, url: str, timeout_ms: int = 20000):
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000

        while time.monotonic() < deadline:
            await self._raise_if_free_game_rate_limited(page, url)
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            await self._handle_device_not_supported_modal(
                page, url, timeout_ms=min(1000, remaining_ms)
            )

            if await self._is_claimed_state(page, url):
                return "claimed", None

            if await self._is_checkout_security_check_visible(page):
                return "security", None

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            payload = await self._wait_for_checkout_ready(
                page, url, timeout_ms=min(1000, remaining_ms)
            )
            if payload is not None:
                return "checkout", payload

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                await page.wait_for_timeout(min(500, remaining_ms))

        return "pending", None

    @staticmethod
    async def _is_checkout_security_check_visible(page: Page) -> bool:
        page_markers = [
            "ONE MORE STEP",
            "PLEASE COMPLETE A SECURITY CHECK TO CONTINUE",
            "PLEASE DRAG THE ICON ON THE BOTTOM TO THE PLACE WHERE IT FITS",
            "PLEASE DRAG THE ICON ON THE LEFT TO THE PLACE WHERE IT FITS",
            "VERIFY THAT YOU ARE HUMAN",
            "VERIFY YOU ARE HUMAN",
        ]
        purchase_frame_markers = [*page_markers, "I AM HUMAN", "SKIP"]
        purchase_frame_marker_pairs = [("PLEASE TRY AGAIN", "VERIFY")]

        # 结账弹窗在等待安全校验时也会把 hCaptcha 控件 iframe 挂在 DOM 里，隐藏的兜底模板
        # 还带着下方这些文案，因此"文本或 iframe 存在"不足以判定"仍在验证"，必须先确认
        # 挑战框本身是否可见、题面是否真的渲染出来。
        for locator in (
            page.get_by_text("One more step", exact=False),
            page.get_by_text("Please complete a security check to continue", exact=False),
        ):
            with suppress(Exception):
                if await locator.first.is_visible():
                    return True

        challenge_frame_urls = await EpicGames._visible_hcaptcha_challenge_frame_urls(page)
        if (
            not challenge_frame_urls
            and await EpicGames._checkout_submit_visible(page)
            and not await EpicGames._any_challenge_view_visible(page)
        ):
            logger.success(
                "Checkout submit button is visible and no challenge panel is present - "
                "treating the security check as cleared | url='{}'",
                page.url,
            )
            return False

        if challenge_frame_urls:
            return True

        page_text = await EpicGames._page_text(page)
        if any(marker in page_text for marker in page_markers):
            return True

        purchase_frame_text = await EpicGames._purchase_frame_text(page)
        return any(marker in purchase_frame_text for marker in purchase_frame_markers) or any(
            all(marker in purchase_frame_text for marker in markers)
            for markers in purchase_frame_marker_pairs
        )

    async def _resolve_checkout_security_check(
        self, page: Page, agent: AgentV, url: str, max_wait_ms: int = 600000
    ) -> bool:
        await self._raise_if_free_game_rate_limited(page, url)
        if not await self._is_checkout_security_check_visible(page):
            return True

        logger.warning(f"Checkout security check detected - starting solve loop. {url=}")

        started_at = time.monotonic()
        attempt = 0

        while (time.monotonic() - started_at) * 1000 < max_wait_ms:
            attempt += 1
            await self._raise_if_free_game_rate_limited(page, url)

            if await self._is_claimed_state(page, url):
                logger.success(f"Checkout security check resolved into claimed state - {url=}")
                return True

            if not await self._is_checkout_security_check_visible(page):
                outcome = await self._observe_checkout_outcome(
                    page, url, timeout_ms=min(10000, max_wait_ms)
                )
                if outcome in {"claimed", "checkout"}:
                    logger.success(
                        "Checkout security check cleared before solve attempt {} into {} - {}",
                        attempt,
                        outcome,
                        url,
                    )
                    return True
                logger.warning(
                    "Checkout security check disappeared without a recoverable checkout state - {}",
                    url,
                )
                return False

            elapsed_seconds = int(time.monotonic() - started_at)
            logger.info(
                f"Solving checkout security check (attempt {attempt}, elapsed {elapsed_seconds}s)"
            )

            if attempt <= 3 or attempt % 2 == 0:
                await self._capture_purchase_debug(
                    page, f"checkout_security_check_attempt_{attempt}", url
                )

            await page.wait_for_timeout(2500)

            solve_failed = False
            try:
                remaining_seconds = max(1.0, max_wait_ms / 1000 - (time.monotonic() - started_at))
                challenge_signal = await wait_for_challenge_signal(
                    agent,
                    context=f"checkout:{attempt}",
                    timeout_seconds=min(
                        settings.EXECUTION_TIMEOUT + settings.RESPONSE_TIMEOUT + 5,
                        remaining_seconds,
                    ),
                )
                if challenge_signal is not ChallengeSignal.SUCCESS:
                    solve_failed = True
                    logger.warning(
                        "Checkout hCaptcha did not succeed | attempt={} | signal={} | url={}",
                        attempt,
                        challenge_signal.value,
                        url,
                    )
            except Exception as err:
                solve_failed = True
                logger.warning(
                    f"Checkout security check solve attempt failed (attempt {attempt}): {err}"
                )
                if attempt <= 3 or attempt % 2 == 0:
                    await self._capture_purchase_debug(
                        page, f"checkout_security_check_failed_{attempt}", url
                    )

            if solve_failed:
                backoff_ms = min(CHECKOUT_CAPTCHA_BACKOFF_MS * attempt, CHECKOUT_CAPTCHA_BACKOFF_MAX_MS)
                remaining_ms = max(0, int(max_wait_ms - (time.monotonic() - started_at) * 1000))
                logger.info(
                    "Checkout hCaptcha attempt {} failed; backing off before retry | backoff_ms={} | url={}",
                    attempt,
                    backoff_ms,
                    url,
                )
                await page.wait_for_timeout(min(1500 + backoff_ms, remaining_ms))
            else:
                await page.wait_for_timeout(1500)

            if await self._is_claimed_state(page, url):
                logger.success(
                    f"Checkout security check solved successfully into claimed state - {url=}"
                )
                return True

            if not await self._is_checkout_security_check_visible(page):
                outcome = await self._observe_checkout_outcome(
                    page,
                    url,
                    timeout_ms=min(
                        10000, max(0, int(max_wait_ms - (time.monotonic() - started_at) * 1000))
                    ),
                )
                if outcome in {"claimed", "checkout"}:
                    logger.success("Checkout security check solved into {} - {}", outcome, url)
                    return True
                logger.warning(
                    "Checkout security check cleared into an indeterminate state - {}", url
                )
                return False

            outcome = await self._observe_checkout_outcome(page, url, timeout_ms=10000)
            logger.debug(
                f"Checkout security check follow-up outcome after attempt {attempt}: {outcome} | {url=}"
            )
            if outcome == "claimed":
                logger.success(f"Checkout security check resolved into claimed state - {url=}")
                return True
            if outcome == "checkout":
                logger.success(f"Checkout security check cleared back to checkout - {url=}")
                return True

        logger.warning(f"Checkout security check remained visible after timeout - {url=}")
        await self._capture_purchase_debug(page, "checkout_security_check_unresolved", url)
        return False

    async def _probe_checkout_challenge(self, page: Page, agent: AgentV, url: str) -> bool:
        logger.debug(f"Probing checkout for latent challenge. {url=}")
        if await self._is_checkout_security_check_visible(page):
            logger.debug(f"Checkout challenge probe found visible challenge before waiting. {url=}")
            return True

        try:
            challenge_signal = await wait_for_challenge_signal(
                agent, context="checkout_probe", timeout_seconds=25
            )
        except Exception as err:
            if await self._is_checkout_security_check_visible(page):
                logger.warning(
                    f"Checkout challenge probe detected challenge artifacts after wait failure: {err} | {url=}"
                )
                return True
            logger.info(f"No solvable latent checkout challenge detected: {err}")
            return False

        logger.debug(
            "Checkout challenge probe completed | signal={} | url={}", challenge_signal.value, url
        )
        await page.wait_for_timeout(1500)
        await self._capture_purchase_debug(page, "checkout_challenge_probe", url)
        return True

    async def _extended_checkout_challenge_probe(
        self, page: Page, agent: AgentV, url: str, timeout_seconds: int = 90
    ) -> bool:
        logger.warning(
            "Checkout remained on Place Order after repeated attempts - running extended challenge probe. {}",
            url,
        )

        try:
            challenge_signal = await wait_for_challenge_signal(
                agent, context="checkout_extended_probe", timeout_seconds=timeout_seconds
            )
        except Exception as err:
            if await self._is_checkout_security_check_visible(page):
                logger.warning(
                    f"Extended checkout challenge probe left a visible challenge behind: {err} | {url=}"
                )
                await self._capture_purchase_debug(page, "checkout_challenge_extended_visible", url)
                return True

            logger.info(
                f"Extended checkout challenge probe ended without a solvable challenge: {err}"
            )
            return False

        logger.debug(
            "Extended checkout challenge probe completed | signal={} | url={}",
            challenge_signal.value,
            url,
        )
        await page.wait_for_timeout(1500)
        await self._capture_purchase_debug(page, "checkout_challenge_extended_probe", url)
        return True

    async def _is_promotion_in_order_history(self, promotion: PromotionGame) -> bool:
        try:
            await self.page.goto(URL_ORDER_HISTORY, wait_until="domcontentloaded", timeout=15000)
            text_content = await self.page.text_content("//pre")
            payload = json.loads(text_content or "{}")
        except Exception as err:
            logger.warning(
                f"Failed to verify order history for promotion '{promotion.title}': {err!r}"
            )
            return False

        for order_payload in payload.get("orders", []):
            with suppress(Exception):
                order = Order(**order_payload)
                if order.orderType != "PURCHASE":
                    continue
                for item in order.items:
                    # 同一款游戏的 PC / Android / iOS SKU 共享同一个 namespace，按 namespace
                    # 匹配会把没领过的平台误判成「已领取」（2026-10-24 实测：iOS 提交因验证码
                    # 超时失败，却被 Android 的订单记录判成已拥有）。offerId 才能精确区分平台
                    # SKU，因此优先用它匹配；只有 promotion 没有 offerId 时才退回 namespace 兜底。
                    if promotion.id:
                        matched = item.offerId == promotion.id
                    else:
                        matched = item.namespace == promotion.namespace
                    if matched:
                        logger.success(
                            "Promotion found in order history - title='{}' namespace='{}' offer='{}'",
                            promotion.title,
                            promotion.namespace,
                            promotion.id,
                        )
                        return True

        return False

    async def _confirm_promotion_claimed(
        self,
        page: Page,
        promotion: PromotionGame,
        *,
        attempts: int = 4,
        revisit_product_page: bool = True,
    ) -> bool:
        url = promotion.url

        for attempt in range(1, attempts + 1):
            if revisit_product_page:
                try:
                    await page.goto(url, wait_until="load", timeout=15000)
                    await page.wait_for_timeout(1500 * attempt)
                except Exception as revisit_err:
                    logger.warning(
                        "Promotion reconciliation could not reopen target page (attempt {}) - "
                        "title='{}' url='{}' err={!r}",
                        attempt,
                        promotion.title,
                        url,
                        revisit_err,
                    )

            await self._handle_device_not_supported_modal(page, url, timeout_ms=5000)

            state, _payload = await self._wait_for_purchase_state(page, url, timeout_ms=12000)
            if state in {"checkout", "security"}:
                logger.warning(
                    "Promotion reconciliation found the checkout flow still active "
                    "(attempt {}) - title='{}' state='{}' url='{}'",
                    attempt,
                    promotion.title,
                    state,
                    url,
                )
                if await self._handle_instant_checkout(
                    page,
                    promotion,
                    allow_finalize=False,
                    timeout_ms=RECONCILIATION_CHECKOUT_TIMEOUT_MS,
                ):
                    logger.success(
                        "🎉 Promotion recovered by resuming checkout during reconciliation "
                        "(attempt {}) - title='{}' url='{}'",
                        attempt,
                        promotion.title,
                        url,
                    )
                    return True

            if await self._is_claimed_state(page, url):
                logger.success(
                    "🎉 Promotion confirmed from product page during reconciliation "
                    "(attempt {}) - title='{}' url='{}'",
                    attempt,
                    promotion.title,
                    url,
                )
                return True

            if await self._is_promotion_in_order_history(promotion):
                logger.success(
                    "🎉 Promotion confirmed via order history during reconciliation "
                    "(attempt {}) - title='{}' url='{}'",
                    attempt,
                    promotion.title,
                    url,
                )
                return True

            if attempt < attempts:
                await page.wait_for_timeout(2500 * attempt)

        return False

    async def _finalize_unconfirmed_checkout(self, page: Page, promotion: PromotionGame) -> bool:
        return await self._confirm_promotion_claimed(page, promotion, attempts=4)

    @staticmethod
    async def _payment_button_state(payment_btn) -> str:
        parts: list[str] = []

        with suppress(Exception):
            text = ((await payment_btn.text_content()) or "").strip()
            if text:
                parts.append(f"text='{text}'")

        for attr in ("disabled", "aria-disabled", "aria-busy", "class"):
            with suppress(Exception):
                value = await payment_btn.get_attribute(attr)
                if value:
                    parts.append(f"{attr}='{value}'")

        return " | ".join(parts) if parts else "state_unavailable"

    async def _assert_checkout_zero_total(
        self, container: PurchaseContainer | None, url: str
    ) -> None:
        checkout_text = ""
        if container is not None:
            with suppress(Exception):
                checkout_text = await container.locator("body").inner_text(timeout=3000)
        if not checkout_text:
            checkout_text = await self._purchase_frame_text(self.page)

        is_safe, reason = _evaluate_checkout_total_safety(checkout_text)
        if not is_safe:
            logger.error(
                "Blocked unattended checkout submit: {} | url='{}'",
                reason,
                url,
            )
            await self._capture_purchase_debug(self.page, "unsafe_checkout_total", url)
            raise EpicUnsafeCheckoutError(
                f"Refused to submit checkout without a verified zero total ({reason}) | url={url}"
            )
        logger.debug("Checkout zero-total guard passed: {} | url='{}'", reason, url)

    async def _submit_place_order(
        self, payment_btn, url: str, *, wpc: PurchaseContainer | None = None
    ) -> bool:
        with suppress(Exception):
            await payment_btn.scroll_into_view_if_needed(timeout=2000)

        async def current_payment_target():
            with suppress(Exception):
                refreshed_wpc, refreshed_btn = await self._active_purchase_container(
                    self.page, place_order_timeout=1000, confirm_timeout=500
                )
                return refreshed_wpc, refreshed_btn
            return wpc, payment_btn

        click_attempts = (
            ("standard", lambda btn: btn.click(timeout=5000)),
            ("force", lambda btn: btn.click(force=True, timeout=5000)),
            ("dispatch", lambda btn: btn.dispatch_event("click", timeout=5000)),
            ("dom", lambda btn: btn.evaluate("(button) => button.click()", timeout=5000)),
            ("keyboard", lambda btn: btn.press("Enter", timeout=2000)),
        )

        for name, action in click_attempts:
            active_wpc, active_btn = await current_payment_target()
            await self._assert_checkout_zero_total(active_wpc, url)
            before_state = await self._payment_button_state(active_btn)
            before_overlay = await self._visible_talon_overlay_id(self.page)
            logger.debug(
                "Submitting place order via {} click. {} | before={}", name, url, before_state
            )

            try:
                await action(active_btn)
            except TimeoutError as err:
                logger.warning(f"Place Order {name} click timed out. {url=} err={err}")
                continue
            except Exception as err:
                logger.warning(f"Place Order {name} click failed. {url=} err={err}")
                continue

            await self.page.wait_for_timeout(1500)
            await self._raise_if_free_game_rate_limited(self.page, url)
            if await self._is_checkout_security_check_visible(self.page):
                logger.debug(f"Place Order {name} click triggered checkout security check. {url=}")
                return True

            if await self._is_claimed_state(self.page, url):
                logger.debug(f"Place Order {name} click moved directly into claimed state. {url=}")
                return True

            if not await self._is_locator_visible(active_btn):
                logger.debug(f"Place Order button disappeared after {name} click. {url=}")
                return True

            after_state = await self._payment_button_state(active_btn)
            overlay_id = await self._visible_talon_overlay_id(self.page)
            if after_state != before_state or overlay_id != before_overlay:
                logger.debug(
                    "Place Order state changed after {} click: {} | before={} | after={} | overlay={}",
                    name,
                    url,
                    before_state,
                    after_state,
                    overlay_id,
                )
                return True

            logger.debug(
                "Place Order {} click had no visible effect yet: {} | {}", name, url, after_state
            )
            await self.page.wait_for_timeout(750)

        logger.warning(
            "All Place Order submission strategies completed without a visible click success. {} | {}",
            url,
            await self._payment_button_state(payment_btn),
        )
        await self.page.wait_for_timeout(1500)
        return False

    async def _observe_checkout_outcome(self, page: Page, url: str, timeout_ms: int = 20000) -> str:
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000
        checkout_visible = False

        while time.monotonic() < deadline:
            await self._raise_if_free_game_rate_limited(page, url)
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            await self._handle_device_not_supported_modal(
                page, url, timeout_ms=min(1000, remaining_ms)
            )

            if await self._is_checkout_security_check_visible(page):
                return "security"

            if await self._is_claimed_state(page, url):
                return "claimed"

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            try:
                await self._active_purchase_container(
                    page,
                    place_order_timeout=min(500, remaining_ms),
                    confirm_timeout=min(500, remaining_ms),
                    log_missing=False,
                )
                checkout_visible = True
            except AssertionError:
                checkout_visible = False

            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms > 0:
                await page.wait_for_timeout(min(1000, remaining_ms))

        return "checkout" if checkout_visible else "pending"

    async def _handle_instant_checkout(
        self,
        page: Page,
        promotion: PromotionGame,
        *,
        allow_finalize: bool = True,
        timeout_ms: int = INSTANT_CHECKOUT_TIMEOUT_MS,
    ) -> bool:
        url = promotion.url
        logger.info("🚀 Triggering Instant Checkout Flow...")
        agent = AgentV(page=page, agent_config=settings)
        deadline = time.monotonic() + max(timeout_ms, 0) / 1000

        def remaining_ms(limit_ms: int) -> int:
            return max(0, min(limit_ms, int((deadline - time.monotonic()) * 1000)))

        async def finalize_unconfirmed() -> bool:
            if not allow_finalize:
                return False
            return await self._finalize_unconfirmed_checkout(page, promotion)

        try:
            state, payload = await self._wait_for_purchase_state(
                page, url, timeout_ms=remaining_ms(25000)
            )
            if state == "claimed":
                logger.success(f"🎉 Instant checkout resolved to claimed state - {url=}")
                return True

            if state == "security":
                if not await self._resolve_checkout_security_check(
                    page, agent, url, max_wait_ms=remaining_ms(600000)
                ):
                    return await finalize_unconfirmed()
                state = "checkout"
                payload = None

            if state != "checkout":
                logger.warning(f"Instant checkout never reached a checkout container - {url=}")
                await self._capture_purchase_debug(page, "instant_checkout_not_reached", url)
                return False

            submission_attempt = 0
            while submission_attempt < 4 and remaining_ms(timeout_ms) > 0:
                if state == "claimed":
                    logger.success(f"🎉 Instant checkout confirmed claim state - {url=}")
                    return True

                if state != "checkout" or payload is None:
                    state, payload = await self._wait_for_purchase_state(
                        page, url, timeout_ms=remaining_ms(10000)
                    )
                    if state == "claimed":
                        logger.success(
                            f"🎉 Instant checkout confirmed claim state after state refresh - {url=}"
                        )
                        return True
                    if state == "security":
                        if not await self._resolve_checkout_security_check(
                            page, agent, url, max_wait_ms=remaining_ms(600000)
                        ):
                            return await finalize_unconfirmed()
                        state = "checkout"
                        payload = None
                        continue
                    if state != "checkout" or payload is None:
                        break

                wpc, payment_btn = payload
                submission_attempt += 1
                logger.debug(
                    "Place Order submission cycle ({}/{}) | button_text={}",
                    submission_attempt,
                    4,
                    await payment_btn.text_content(),
                )
                click_progressed = await self._submit_place_order(payment_btn, url, wpc=wpc)
                if not click_progressed:
                    logger.warning(
                        "Place Order submission produced no immediate progress; falling back to checkout probes. {}",
                        url,
                    )

                if await self._is_checkout_security_check_visible(page):
                    if not await self._resolve_checkout_security_check(
                        page, agent, url, max_wait_ms=remaining_ms(600000)
                    ):
                        return await finalize_unconfirmed()
                    outcome = await self._observe_checkout_outcome(
                        page, url, timeout_ms=remaining_ms(20000)
                    )
                    logger.debug(
                        f"Checkout outcome after solving security check: {outcome} | {url=}"
                    )
                    if outcome == "claimed":
                        logger.success(
                            f"🎉 Instant checkout confirmed claim state after security check - {url=}"
                        )
                        return True
                    state = "checkout" if outcome == "checkout" else outcome
                    payload = None
                    continue

                logger.debug("No explicit checkout security check detected after Place Order")
                with suppress(Exception):
                    await self._probe_checkout_challenge(page, agent, url)

                outcome = await self._observe_checkout_outcome(
                    page, url, timeout_ms=remaining_ms(20000)
                )
                logger.debug(f"Checkout outcome after Place Order: {outcome} | {url=}")
                if outcome == "claimed":
                    logger.success(
                        f"🎉 Instant checkout confirmed claim state after Place Order - {url=}"
                    )
                    return True
                if outcome == "checkout" and submission_attempt >= 2:
                    probe_timeout_seconds = remaining_ms(90000) // 1000
                    if probe_timeout_seconds <= 0:
                        break
                    challenge_detected = await self._extended_checkout_challenge_probe(
                        page, agent, url, timeout_seconds=probe_timeout_seconds
                    )
                    if challenge_detected and await self._is_checkout_security_check_visible(page):
                        if not await self._resolve_checkout_security_check(
                            page, agent, url, max_wait_ms=remaining_ms(600000)
                        ):
                            return await finalize_unconfirmed()
                    if challenge_detected:
                        outcome = await self._observe_checkout_outcome(
                            page, url, timeout_ms=remaining_ms(30000)
                        )
                        logger.debug(f"Checkout outcome after extended probe: {outcome} | {url=}")
                        if outcome == "claimed":
                            logger.success(
                                f"🎉 Instant checkout confirmed claim state after extended probe - {url=}"
                            )
                            return True
                state = "checkout" if outcome == "checkout" else outcome
                payload = None

            if remaining_ms(timeout_ms) <= 0:
                logger.warning(f"Instant checkout reached its total timeout - {url=}")
            logger.warning(f"Instant checkout ended without a confirmed claim state - {url=}")
            await self._capture_purchase_debug(page, "instant_checkout_unconfirmed", url)
            if not allow_finalize:
                return False
            return await self._finalize_unconfirmed_checkout(page, promotion)

        except EpicFreeGameRateLimitError:
            logger.error(
                "Epic free-game redemption rate limit detected; stopping this run - {}", url
            )
            raise
        except EpicUnsafeCheckoutError:
            raise
        except Exception as err:
            logger.warning(f"Instant checkout warning: {err}")
            await self._capture_purchase_debug(page, "instant_checkout_warning", url)
            with suppress(Exception):
                logger.debug(f"Instant checkout fallback | current_url={page.url}")
            await self._handle_device_not_supported_modal(page, url, timeout_ms=5000)
            if await self._is_claimed_state(page, url):
                logger.success(f"🎉 Instant checkout recovered into claimed state - {url=}")
                return True

            if not allow_finalize:
                return False
            return await self._finalize_unconfirmed_checkout(page, promotion)

    async def add_promotion_to_cart(
        self, page: Page, promotions: List[PromotionGame]
    ) -> tuple[bool, int, List[str]]:
        has_pending_cart_items = False
        instant_claimed = 0
        failed_urls: List[str] = []

        if (
            aggregate_claim_enabled is not None
            and aggregate_claim_enabled()
            and len(promotions) > 1
        ):
            claimed_ids = await claim_aggregated_batch(self, page, promotions)
            if claimed_ids:
                instant_claimed += len(claimed_ids)
                promotions = [p for p in promotions if p.id not in claimed_ids]

        for promotion in promotions:
            url = promotion.url
            game_title = promotion.title
            if not await self._goto_product_page(page, url, game_title):
                failed_urls.append(url)
                continue

            # 404 检测
            title = await page.title()
            if "404" in title or "Page Not Found" in title:
                logger.error(f"❌ Invalid URL (404 Page): {url}")
                failed_urls.append(url)
                continue

            # 处理年龄限制弹窗
            try:
                continue_btn = page.locator("//button//span[text()='Continue']")
                if await continue_btn.is_visible():
                    await continue_btn.click()
            except Exception:
                pass

            # ------------------------------------------------------------
            # 🔥 新思路：彻底解决按钮识别问题 (黑名单机制 + 智能点击)
            # ------------------------------------------------------------

            # 1. 找到当前商店的购买 CTA（轮询全部候选选择器，避免慢速线路未渲染完误判）
            purchase_btn = await self._find_purchase_cta(page, timeout_ms=40000)

            # 2. 如果等待后依然未找到可见购买按钮：
            #    不再通过扫描整页文本来假定“已拥有”（见 Issue #41），仅以订单历史中的
            #    offerId 记录作为权威拥有证据；否则保存现场并标记为未确认失败。
            cta_visible = False
            with suppress(Exception):
                cta_visible = await purchase_btn.is_visible()

            # 1b. 首次打开商品页可能整页没渲染出购买按钮（实测同一页面重开后 9~30 秒内
            #     按钮即稳定出现）。按钮不可见时重开页面再找最多 3 次，避免慢加载被误判 unconfirmed。
            for reload_attempt in range(1, 4):
                if cta_visible:
                    break
                logger.warning(
                    "Purchase CTA not visible after wait; reloading product page and retrying "
                    "({}/3) - title='{}' url='{}'",
                    reload_attempt,
                    game_title,
                    url,
                )
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(4000)
                except Exception as reload_err:
                    logger.debug("Product page reload for CTA retry failed - err={!r}", reload_err)
                purchase_btn = await self._find_purchase_cta(page, timeout_ms=25000)
                with suppress(Exception):
                    cta_visible = await purchase_btn.is_visible()

            if not cta_visible:
                # 先抓现场再查订单历史：订单历史探针会把当前页面导航到 JSON 接口，
                # 放在它之后截图只能拿到订单 JSON，看不到商品页真实状态（锁区/验证页/空页）。
                await self._capture_purchase_debug(page, "button_missing", url)
                if await self._is_promotion_in_order_history(promotion):
                    logger.success(
                        "Purchase button not visible, but promotion is confirmed in order history - "
                        "title='{}' url='{}'",
                        game_title,
                        url,
                    )
                    continue
                logger.warning(
                    "Could not locate a visible purchase CTA button; marking promotion as "
                    "unconfirmed instead of assuming owned - title='{}' url='{}'",
                    game_title,
                    url,
                )
                failed_urls.append(url)
                continue

            # 3. 获取按钮上下文
            btn_text, _container_text, disabled, aria_disabled = (
                await self._log_purchase_button_context(page, purchase_btn, url)
            )
            btn_text_upper = btn_text.upper()

            logger.debug(f"👉 Found Button: '{btn_text}'")

            # 4. 严格拥有判断：仅当按钮本身明确显示已拥有文案时才直接跳过；
            #    普通 disabled（如 Loading / Unavailable / Coming Soon）不能直接当成已入库。
            if any(marker in btn_text_upper for marker in STRICT_OWNED_BUTTON_MARKERS):
                logger.success(
                    f"Game already claimed / already in library - title='{game_title}' text='{btn_text}' url='{url}'"
                )
                continue

            if disabled is not None or aria_disabled == "true":
                await self._capture_purchase_debug(page, "button_disabled", url)
                if await self._is_promotion_in_order_history(promotion):
                    logger.success(
                        "Purchase button is disabled and promotion is confirmed in order history - "
                        "title='{}' text='{}' url='{}'",
                        game_title,
                        btn_text,
                        url,
                    )
                    continue
                logger.warning(
                    "Purchase button is disabled without ownership evidence; marking unconfirmed - "
                    "title='{}' text='{}' url='{}'",
                    game_title,
                    btn_text,
                    url,
                )
                failed_urls.append(url)
                continue

            # 5. 白名单检查 (Add to Cart 特殊处理)
            # 如果包含 'CART'，说明是加入购物车流程
            if "CART" in btn_text_upper:
                logger.debug(f"🛒 Logic: Add To Cart - {url=}")
                if not await self._click_purchase_button(page, purchase_btn, url):
                    failed_urls.append(url)
                    continue
                has_pending_cart_items = True
                continue

            # 6. 默认处理 (盲点逻辑)
            # 只要不是黑名单，也不是购物车，统统当做 "Get/Purchase" 直接点击！
            # 不管它写的是 'Get', 'Free', 'Purchase', 'Buy Now'，只要 API 说是免费的，我们就点！
            logger.debug(f"⚡️ Logic: Aggressive Click (Text: {btn_text}) - {url=}")
            if await EpicGames._is_device_not_supported_visible(page):
                logger.warning(
                    f"Pre-click: device not supported modal detected, dismissing first. {url=}"
                )
                await EpicGames._handle_device_not_supported_modal(page, url, timeout_ms=5000)

            if not await self._click_purchase_button(page, purchase_btn, url):
                failed_urls.append(url)
                continue

            await self._handle_device_not_supported_modal(page, url)

            # 点击后，转入即时结账流程
            if await self._handle_instant_checkout(page, promotion):
                instant_claimed += 1
            else:
                failed_urls.append(url)
            # ------------------------------------------------------------

        return has_pending_cart_items, instant_claimed, failed_urls

    async def _ensure_cart_contains_only_free_items(self, page: Page) -> None:
        """Preserve any pre-existing cart contents and block unattended checkout if paid items exist."""
        cards = await page.query_selector_all("//div[@data-testid='offer-card-layout-wrapper']")
        if not cards:
            cards = await page.query_selector_all("[data-testid*='offer-card']")
        if not cards:
            await self._capture_purchase_debug(page, "cart_items_unverifiable", URL_CART)
            raise EpicUnsafeCheckoutError(
                "Could not verify Epic cart offer cards before checkout; "
                "aborting unattended cart checkout to preserve existing cart state."
            )

        non_free_items: list[str] = []
        for index, card in enumerate(cards, 1):
            card_text = ""
            with suppress(Exception):
                card_text = (await card.inner_text()) or ""
            if not card_text:
                with suppress(Exception):
                    card_text = (await card.text_content()) or ""
            if not _is_cart_card_free(card_text):
                snippet = " ".join(card_text.split())[:120] or f"card#{index}"
                non_free_items.append(snippet)

        if non_free_items:
            logger.error(
                "Pre-existing non-free item(s) detected in Epic cart ({}); preserving cart "
                "untouched and aborting unattended cart checkout.",
                len(non_free_items),
            )
            await self._capture_purchase_debug(page, "cart_preserved_non_free", URL_CART)
            raise EpicUnsafeCheckoutError(
                "Epic cart contains non-free item(s); existing cart contents were preserved "
                "untouched and unattended cart checkout was aborted."
            )

    async def _purchase_free_game(self, max_attempts: int = 3):
        last_error: Exception | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                await self.page.goto(URL_CART, wait_until="domcontentloaded")
                logger.debug("Verifying Epic cart contains only free items before checkout")
                await self._ensure_cart_contains_only_free_items(self.page)

                agent = AgentV(page=self.page, agent_config=settings)
                await self.page.click("//button//span[text()='Check Out']")
                await self._agree_license(self.page)

                logger.debug("Move to webPurchaseContainer iframe")
                wpc, payment_btn = await self._active_purchase_container(self.page)
                await self._assert_checkout_zero_total(wpc, URL_CART)
                logger.debug("Click payment button")
                await self._uk_confirm_order(wpc)
                challenge_signal = await wait_for_challenge_signal(
                    agent,
                    context=f"cart_purchase:{attempt}",
                    timeout_seconds=settings.EXECUTION_TIMEOUT + settings.RESPONSE_TIMEOUT + 5,
                )
                if challenge_signal is ChallengeSignal.SUCCESS:
                    return
                raise RuntimeError(f"cart purchase hCaptcha returned {challenge_signal.value}")
            except (EpicUnsafeCheckoutError, EpicFreeGameRateLimitError):
                raise
            except Exception as err:
                last_error = err
                logger.warning(
                    "Failed to complete cart purchase captcha | attempt={}/{} | err={!r}",
                    attempt,
                    max_attempts,
                    err,
                )
                if attempt < max_attempts:
                    with suppress(Exception):
                        await self.page.reload(wait_until="domcontentloaded")
                    await self.page.wait_for_timeout(2000)

        raise RuntimeError(
            f"Failed to complete cart purchase after {max_attempts} attempts"
        ) from last_error

    @retry(retry=retry_if_exception_type(TimeoutError), stop=stop_after_attempt(2), reraise=True)
    async def collect_weekly_games(self, promotions: List[PromotionGame]):
        has_cart_items, instant_claimed, failed_urls = await self.add_promotion_to_cart(
            self.page, promotions
        )
        cart_claimed = False

        if has_cart_items:
            await self._purchase_free_game()
            try:
                await self.page.wait_for_url(URL_CART_SUCCESS)
                logger.success("🎉 Successfully collected cart games")
                cart_claimed = True
            except TimeoutError:
                logger.warning("Failed to collect cart games")

        recovered_urls: list[str] = []
        if failed_urls:
            promotions_by_url = {promotion.url: promotion for promotion in promotions}
            remaining_failed_urls: list[str] = []
            for failed_url in failed_urls:
                promotion = promotions_by_url.get(failed_url)
                if promotion is None:
                    remaining_failed_urls.append(failed_url)
                    continue

                logger.warning(
                    "Running final reconciliation for unconfirmed promotion - title='{}' url='{}'",
                    promotion.title,
                    failed_url,
                )
                if await self._confirm_promotion_claimed(
                    self.page, promotion, attempts=3, revisit_product_page=True
                ):
                    recovered_urls.append(failed_url)
                    continue
                remaining_failed_urls.append(failed_url)

            failed_urls = remaining_failed_urls

        if failed_urls:
            raise RuntimeError(
                "Failed to confirm claim flow for promotions: " + ", ".join(failed_urls)
            )

        if has_cart_items and not cart_claimed:
            raise RuntimeError("Failed to confirm cart checkout success")

        if instant_claimed:
            logger.success(f"🎉 Confirmed {instant_claimed} instant claim(s)")
        if recovered_urls:
            logger.success(
                "🎉 Final reconciliation recovered {} promotion(s): {}",
                len(recovered_urls),
                ", ".join(recovered_urls),
            )
        elif not has_cart_items:
            logger.success("🎉 Process completed (No cart items pending)")
