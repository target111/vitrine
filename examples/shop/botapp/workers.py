"""Background workers: the payment reconciler pushes proactive messages."""

from __future__ import annotations

from domain.services import CatalogService, OrderService, PaymentGateway

from vitrine import Delivery
from vitrine.logging import audit

from . import views


async def reconcile_payments(
    orders: OrderService,
    gateway: PaymentGateway,
    catalog: CatalogService,
    delivery: Delivery,
) -> None:
    """Runs on its own schedule; no Update exists — proactive send only."""
    pending = await orders.pending()
    if not pending:
        return

    for order in await gateway.poll_confirmations(pending):
        product = await catalog.get(order.sku)
        # try_send: one buyer who blocked the bot mustn't cost the others theirs
        await delivery.try_send(order.chat_id, views.order_confirmed(order, product))
        audit("order.confirmed", order=order.id, chat=order.chat_id)
