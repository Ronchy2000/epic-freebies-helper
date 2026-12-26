import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from services import epic_authorization_service as auth
from services import epic_games_service as games
from services.epic_aggregated_service import _is_claimable
from utils import redact_sensitive_text


def test_login_response_drops_private_data_and_ignores_previous_page(monkeypatch):
    page = object()
    service = auth.EpicAuthorization(page)
    code = "errors.com.epicgames.accountportal.captcha_invalid"
    response = SimpleNamespace(
        url="https://www.epicgames.com/id/api/login?token=private-query",
        status=400,
        request=SimpleNamespace(method="POST"),
        frame=SimpleNamespace(page=object()),
        json=AsyncMock(return_value={"errorCode": code, "metadata": "private-body"}),
    )
    log = Mock()
    monkeypatch.setattr(auth, "logger", log)
    asyncio.run(service._on_response_anything(response))
    assert service._login_error_signal.empty()
    response.frame.page = page
    asyncio.run(service._on_response_anything(response))
    assert service._login_error_signal.get_nowait() == {"errorCode": code}
    assert "private" not in str(log.mock_calls)
    assert "private" not in redact_sensitive_text(response.url + "#private-fragment")


@pytest.mark.parametrize(
    ("rows", "selected"),
    [
        (["other@example.test"], False),
        (["xuser@example.test", "user@example.test.invalid"], False),
        (["u***@example.test"], False),
        (["user@example.test", "USER@example.test"], False),
        (["other@example.test", "Account USER@example.test"], True),
    ],
)
def test_store_chooser_requires_one_exact_email(monkeypatch, rows, selected):
    monkeypatch.setattr(auth, "settings", SimpleNamespace(EPIC_EMAIL="user@example.test"))
    matches = Mock(click=AsyncMock())

    def narrow(*, has_text):
        matches.count = AsyncMock(return_value=sum(bool(has_text.search(row)) for row in rows))
        return matches

    buttons = Mock(count=AsyncMock(return_value=len(rows)), filter=narrow)
    page = Mock()
    page.get_by_role.return_value.filter.return_value = buttons
    assert asyncio.run(auth.EpicAuthorization(page)._select_store_sign_in_account()) is selected
    assert matches.click.await_count == int(selected)


@pytest.mark.parametrize(
    ("path", "button", "owned"),
    [
        ("/target", "IN LIBRARY", True),
        ("/target", "NOT OWNED", False),
        ("/other", "IN LIBRARY", False),
        ("/target", "GET", False),
        ("/target", "", False),
    ],
)
def test_ownership_requires_target_page_and_exact_button(monkeypatch, path, button, owned):
    page = SimpleNamespace(url="https://example.test" + path, frames=[])
    monkeypatch.setattr(games.EpicGames, "_purchase_button_text", AsyncMock(return_value=button))
    monkeypatch.setattr(games.EpicGames, "_combined_text", AsyncMock(return_value="DLC IN LIBRARY"))
    result = asyncio.run(games.EpicGames._is_claimed_state(page, "https://example.test/target"))
    assert result is owned


@pytest.mark.parametrize("failure", [None, PlaywrightTimeoutError("unknown dispatch")])
def test_checkout_click_never_force_submits_on_slow_response(failure):
    button = AsyncMock()
    button.click.side_effect = failure
    page = SimpleNamespace(frames=[], wait_for_timeout=AsyncMock())
    container = Mock()
    container.locator.return_value.inner_text = AsyncMock(return_value="Total $0.00")
    game = games.EpicGames(page)
    result = asyncio.run(game._submit_place_order(button, "https://example.test", wpc=container))
    assert result is (failure is None)
    button.click.assert_awaited_once_with(timeout=5000)
    button.dispatch_event.assert_not_awaited()


def test_history_probe_preserves_checkout_and_excludes_other_offers_and_refunds():
    item = {"namespace": "a" * 32, "description": "Game", "offerId": "android"}
    refund = dict(item, offerId="pc")
    orders = [
        {"orderType": "PURCHASE", "orderId": "one", "items": [item]},
        {"orderType": "REFUND", "orderId": "two", "items": [refund]},
    ]
    response = SimpleNamespace(
        ok=True, url=games.URL_ORDER_HISTORY, json=AsyncMock(return_value={"orders": orders})
    )
    tab = SimpleNamespace(goto=AsyncMock(return_value=response), close=AsyncMock())
    page = SimpleNamespace(context=SimpleNamespace(new_page=AsyncMock(return_value=tab)))
    game = games.EpicGames(page)
    promotion = SimpleNamespace(id="pc", namespace=item["namespace"])
    assert not asyncio.run(game._is_promotion_in_order_history(promotion))
    tab.close.assert_awaited_once()
    promotion.id = "android"
    assert asyncio.run(game._is_promotion_in_order_history(promotion))
    assert tab.close.await_count == 2


def test_reconciliation_checks_late_order_without_resubmitting():
    promotion = SimpleNamespace(id="pc", url="https://example.test/game")
    page = SimpleNamespace(url=promotion.url, goto=AsyncMock(), wait_for_timeout=AsyncMock())
    game = games.EpicGames(page)
    game._is_promotion_in_order_history = AsyncMock(side_effect=[False, True])
    game._observe_checkout_outcome = AsyncMock(return_value="checkout")
    game._handle_instant_checkout = AsyncMock()
    assert asyncio.run(game._confirm_promotion_claimed(page, promotion, attempts=1))
    game._handle_instant_checkout.assert_not_awaited()
    assert game._is_promotion_in_order_history.await_count == 2


def test_sent_order_is_never_clicked_again_after_security_check(monkeypatch):
    page = Mock()
    game = games.EpicGames(page)
    monkeypatch.setattr(games, "AgentV", Mock())
    game._wait_for_purchase_state = AsyncMock(return_value=("checkout", (object(), object())))
    game._is_checkout_security_check_visible = AsyncMock(return_value=True)
    game._resolve_checkout_security_check = AsyncMock(return_value=True)
    game._observe_checkout_outcome = AsyncMock(return_value="checkout")
    game._capture_purchase_debug = AsyncMock()

    async def submit(*args, **kwargs):
        handler = page.on.call_args.args[1]
        handler(SimpleNamespace(method="POST", url="https://example.test/api/confirm-order"))
        return True

    game._submit_place_order = AsyncMock(side_effect=submit)
    promotion = SimpleNamespace(url="https://example.test/game")
    assert not asyncio.run(game._handle_instant_checkout(page, promotion, allow_finalize=False))
    game._submit_place_order.assert_awaited_once()
    page.remove_listener.assert_called_once_with("request", page.on.call_args.args[1])


def test_partial_aggregate_does_not_resubmit_unconfirmed_items(monkeypatch):
    assert not _is_claimable("Get (disabled)")
    assert not _is_claimable("Get more information")
    assert _is_claimable("Get")
    page = object()
    game = games.EpicGames(page)
    promotions = [SimpleNamespace(id=key, url=f"https://example.test/{key}") for key in "ab"]
    monkeypatch.setattr(games, "aggregate_claim_enabled", lambda: True)
    monkeypatch.setattr(games, "claim_aggregated_batch", AsyncMock(return_value=({"a"}, {"b"})))
    game._goto_product_page = AsyncMock()
    assert asyncio.run(game.add_promotion_to_cart(page, promotions)) == (
        False,
        1,
        [promotions[1].url],
    )
    game._goto_product_page.assert_not_awaited()
