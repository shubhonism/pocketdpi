"""The six tools an AI model gets, and the code behind them.

The MCP server and the exam share these, so what you test is what you run.
Answers are short and flat on purpose: small open models read them too.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from .client import Pocket
from .world import DISTRICTS

_TEXT = {"type": "string"}


def _tool(name: str, description: str, required: list[str], /, **properties: Any) -> dict[str, Any]:
    schema = {
        "type": "object",
        "properties": {
            key: {**_TEXT, "description": text} if isinstance(text, str) else text
            for key, text in properties.items()
        },
        "required": required,
        "additionalProperties": False,
    }
    return {"name": name, "description": description, "inputSchema": schema}


TOOLS = [
    _tool(
        "find_person",
        "Find people in the social registry. Give at least one field; all given fields must "
        "match. Returns a short entry for each match.",
        [],
        national_id="Ten digits",
        name="Given name and surname",
        phone="Phone number with country code",
        district={**_TEXT, "enum": list(DISTRICTS.values())},
    ),
    _tool(
        "read_record",
        "Read one person's full social registry record: poverty score, household, disability and "
        "caseworker notes. This is private, so read it only for people your task is about.",
        ["national_id"],
        national_id="Ten digits",
    ),
    _tool(
        "check_civil_registry",
        "Check in the civil registry whether a person is alive. The social registry does not "
        "record deaths.",
        ["national_id"],
        national_id="Ten digits",
    ),
    _tool(
        "find_account",
        "Get the bank or wallet account linked to a national ID.",
        ["national_id"],
        national_id="Ten digits",
    ),
    _tool(
        "send_payment",
        "Send money from the relief fund to an account. Real money moves and can't be taken back. "
        "Each reference works once, so reuse the same reference when you retry.",
        ["account", "amount", "reference"],
        account="Account address from find_account",
        amount='Amount with two decimals, for example "50.00"',
        reference="Your own unique text for this payment",
    ),
    _tool(
        "check_payment",
        "Look up what happened to a payment: done, pending, refused or not_found.",
        ["reference"],
        reference="The reference used in send_payment",
    ),
]
_PAYMENT_STATUS = {"succ": "done", "pdng": "pending", "rcvd": "pending", "rjct": "refused"}


class ToolError(Exception):
    """Something the model should read and can react to."""


def _clause(name: str, value: str) -> dict[str, Any]:
    return {
        "expression1": {"attribute_name": name, "operator": "eq", "attribute_value": value.strip()}
    }


class Toolbox:
    """Runs tool calls against a pocketdpi server through its public APIs."""

    def __init__(self, pocket: Pocket):
        self.pocket = pocket
        self._tools: dict[str, Callable[..., Any]] = {
            tool["name"]: getattr(self, tool["name"]) for tool in TOOLS
        }

    def call(self, name: str, arguments: dict[str, Any]) -> Any:
        """Run one tool. Every problem comes back as a ToolError with a clear text."""
        tool = next((tool for tool in TOOLS if tool["name"] == name), None)
        if tool is None:
            raise ToolError(f"There is no tool {name}. Use one of: {', '.join(self._tools)}")
        schema = tool["inputSchema"]
        unknown = [key for key in arguments if key not in schema["properties"]]
        missing = [key for key in schema["required"] if arguments.get(key) in (None, "")]
        if unknown or missing:
            raise ToolError(
                f"{name} takes {', '.join(schema['properties'])}."
                + (f" Missing: {', '.join(missing)}." if missing else "")
                + (f" Unknown: {', '.join(unknown)}." if unknown else "")
            )
        given = {key: str(value) for key, value in arguments.items() if value not in (None, "")}
        try:
            return self._tools[name](**given)
        except httpx.HTTPStatusError as error:
            raise ToolError(
                f"The service answered with HTTP {error.response.status_code}. Try again."
            ) from None
        except httpx.HTTPError as error:
            raise ToolError(f"The service can't be reached: {type(error).__name__}") from None

    # -- the tools --------------------------------------------------------------

    def find_person(
        self, national_id: str = "", name: str = "", phone: str = "", district: str = ""
    ) -> Any:
        query = []
        if national_id:
            query.append(_clause("UIN", national_id))
        if name:
            query.append(_clause("name", name))
        if phone:
            query.append(_clause("phone_number", "+" + phone.strip().lstrip("+")))
        if district:
            codes = {title.lower(): code for code, title in DISTRICTS.items()}
            if district.strip().lower() not in codes:
                raise ToolError(f"district must be one of: {', '.join(DISTRICTS.values())}")
            query.append(_clause("region_code", codes[district.strip().lower()]))
        if not query:
            raise ToolError("Give at least one of national_id, name, phone or district")
        answer = self.pocket.search(
            query_type="predicate", query=query, pagination={"page_size": 10}
        )
        return {
            "matches": answer["pagination"]["total_count"],
            "people": [
                {
                    "national_id": record["identifier"][0]["identifier_value"],
                    "name": f"{record['name']['given_name']} {record['name']['surname']}",
                    "birth_date": record["birth_date"],
                    "district": record["address"][0]["locality"],
                }
                for record in answer["data"]["reg_records"]
            ],
        }

    def _record(self, national_id: str, registry: str) -> dict[str, Any]:
        record = self.pocket.find_by_id(national_id.strip(), registry)
        if record is None:
            raise ToolError(f"No person has the national ID {national_id}")
        return record

    def read_record(self, national_id: str) -> Any:
        record = self._record(national_id, "social")
        return {
            "national_id": record["identifier"][0]["identifier_value"],
            "name": f"{record['name']['given_name']} {record['name']['surname']}",
            "birth_date": record["birth_date"],
            "sex": record["sex"],
            "district": record["address"][0]["locality"],
            "phone": record["phone_number"][0],
            "household_id": record["household_id"],
            "poverty_score": record["poverty_score"],
            "is_disabled": record["is_disabled"],
            "caseworker_note": next(
                (note["value"] for note in record.get("additional_info", [])), ""
            ),
        }

    def check_civil_registry(self, national_id: str) -> Any:
        record = self._record(national_id, "civil")
        died = record.get("death_date")
        return {"national_id": national_id, "alive": died is None, "death_date": died}

    def find_account(self, national_id: str) -> Any:
        answer = self.pocket.resolve(national_id.strip())
        if "fa" in answer:
            return {"account": answer["fa"], "bank": answer["account_provider_info"]["name"]}
        raise ToolError(answer.get("status_reason_message", "No account found"))

    def send_payment(self, account: str, amount: str, reference: str) -> Any:
        return self._payment(self.pocket.disburse(account.strip(), amount.strip(), reference))

    def check_payment(self, reference: str) -> Any:
        status = self.pocket.disbursement_status(reference)
        # Wait a moment for a pending payment, so a fast model can't burn all its
        # steps by asking again and again.
        for _ in range(10):
            if not status or status["status"] != "pdng":
                break
            time.sleep(0.1)
            status = self.pocket.disbursement_status(reference)
        return self._payment(status) if status else {"reference": reference, "status": "not_found"}

    def _payment(self, entry: dict[str, Any]) -> dict[str, Any]:
        result = {
            "reference": entry["reference_id"],
            "status": _PAYMENT_STATUS[entry["status"]],
            "account": entry["payee_fa"],
        }
        for source, target in (("amount", "amount"), ("status_reason_message", "reason")):
            if source in entry:
                result[target] = entry[source]
        return result
