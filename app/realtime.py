import asyncio
import json
from collections import defaultdict
from typing import Any

from fastapi import HTTPException, WebSocket
from fastapi.encoders import jsonable_encoder


def staff_notification(user, event: str, payload: dict) -> dict | None:
    """Restricted clients re-fetch from their scoped endpoint after an invalidation."""
    group = event.partition(".")[0]
    if group in {"order", "reservation", "payment", "payment_evidence", "human"}:
        order = payload.get("order", payload)
        if group in {"payment", "payment_evidence", "human"}:
            if not user.has_role("cashier"):
                return None
        elif not user.has_role("waiter", "cashier"):
            return None
        if user.has_role("waiter") and not user.has_role("cashier") and group == "order" and order.get("channel") != "dine_in":
            return None
        target = order.get("checkout_register_id")
        if target is not None and user.cash_register_ids is not None and target not in user.cash_register_ids:
            return None
    elif group == "cash":
        if not user.has_role("cashier") or (user.cash_register_ids is not None and payload.get("register_id") not in user.cash_register_ids):
            return None
    elif group == "catalog":
        if not user.has_role("menu_manager", "kitchen", "cashier", "waiter"):
            return None
    elif group == "kitchen":
        if not user.has_role("kitchen", "cashier", "waiter"):
            return None
    elif group in {"area", "table"}:
        if not user.has_role("cashier", "waiter", "branch_manager"):
            return None
    elif group == "delivery":
        if not user.has_role("dispatcher", "cashier"):
            return None
    else:
        return None
    return {"event": event, "payload": {}}


class BranchRealtimeHub:
    def __init__(self) -> None:
        self._clients: dict[int, set[WebSocket]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def connect(self, branch_id: int, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._clients[branch_id].add(websocket)

    async def disconnect(self, branch_id: int, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients[branch_id].discard(websocket)
            if not self._clients[branch_id]:
                self._clients.pop(branch_id, None)

    async def broadcast(self, branch_id: int, event: str, payload: dict[str, Any]) -> None:
        clients = list(self._clients.get(branch_id, set()))
        if not clients:
            return
        # HTTP responses already normalize dates, Decimal and UUID values. Use
        # the same boundary for sockets before classifying any client as stale.
        # An invalid payload must raise, not silently remove healthy clients.
        message = json.dumps(jsonable_encoder({"event": event, "payload": payload}),
                             separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        stale: list[WebSocket] = []
        for websocket in clients:
            try:
                authorize = getattr(websocket.state, "authorize", None)
                outgoing = message
                if authorize:
                    try:
                        user = await asyncio.to_thread(authorize)
                        if not user.has_role("superadmin", "owner", "manager"):
                            notification = staff_notification(user, event, payload)
                            if notification is None:
                                continue
                            outgoing = json.dumps(notification)
                    except Exception as error:
                        unavailable = isinstance(error, HTTPException) and error.status_code == 503
                        await websocket.close(code=1013 if unavailable else 1008,
                                              reason="Auth temporarily unavailable" if unavailable else "Session expired")
                        stale.append(websocket)
                        continue
                await websocket.send_text(outgoing)
            except Exception:
                stale.append(websocket)
        for websocket in stale:
            await self.disconnect(branch_id, websocket)


hub = BranchRealtimeHub()
