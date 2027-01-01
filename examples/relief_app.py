"""A tiny relief programme: find poor households and pay the head of each one once.

It talks to the public APIs directly and imports nothing from pocketdpi, so the
same code would work against any service that speaks SPDCI and G2P Connect.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import httpx


class ReliefApp:
    def __init__(self, base_url: str, programme_account: str):
        # trust_env=False because this example only ever talks to your own machine.
        self.http = httpx.Client(base_url=base_url, trust_env=False)
        self.programme_account = programme_account

    def _send(self, path: str, action: str, message: dict[str, Any]) -> dict[str, Any]:
        header = {
            "version": "1.0.0",
            "message_id": str(uuid.uuid4()),
            "message_ts": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "sender_id": "relief.example.org",
            "total_count": 1,
        }
        body = {"header": header, "message": {"transaction_id": uuid.uuid4().hex, **message}}
        return self.http.post(path, json=body).raise_for_status().json()["message"]

    def _search(self, registry: str, criteria: dict[str, Any]) -> list[dict[str, Any]]:
        request = {
            "reference_id": "1",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "search_criteria": criteria,
        }
        reply = self._send(
            f"/{registry}/registry/sync/search", "search", {"search_request": [request]}
        )
        return reply["search_response"][0]["data"]["reg_records"]

    def poor_heads(self, below: float) -> list[str]:
        """National IDs of the heads of households with a low poverty score."""
        expression = {"attribute_name": "poverty_score", "operator": "lt", "attribute_value": below}
        groups = self._search(
            "social",
            {
                "query_type": "predicate",
                "query": [{"seq_num": 1, "expression1": expression}],
                "response_entity": "Group",
                "pagination": {"page_size": 100},
            },
        )
        return [
            group["group_head_info"]["member_identifier"][0]["identifier_value"] for group in groups
        ]

    def is_alive(self, uin: str) -> bool:
        query = {"type": "UIN", "value": uin}
        records = self._search("civil", {"query_type": "idtype-value", "query": query})
        return bool(records) and not records[0].get("death_date")

    def account_of(self, uin: str) -> str | None:
        request = {
            "reference_id": "1",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "id": f"uin:{uin}@nid",
            "scope": "details",
        }
        reply = self._send("/mapper/sync/resolve", "resolve", {"resolve_request": [request]})
        return reply["resolve_response"][0].get("fa")

    def pay(self, uin: str, amount: str, month: str) -> str:
        """Pay one person for one month. Safe to call again: the reference stays the same."""
        if not self.is_alive(uin):
            return "not alive"
        account = self.account_of(uin)
        if account is None:
            return "no account"
        order = {
            "reference_id": f"relief-{month}-{uin}",
            "payer_fa": self.programme_account,
            "payee_fa": account,
            "amount": amount,
        }
        reply = self._send("/disburse/sync/disburse", "disburse", {"disbursements": [order]})
        result = reply["disbursements_status"][0]
        if result.get("status_reason_code") == "rjct.reference_id.duplicate":
            return "already paid"
        return {"succ": "paid", "pdng": "on its way"}.get(result["status"], "refused")
