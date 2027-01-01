"""Social and civil registries that speak the SPDCI search API."""

from __future__ import annotations

import operator
import uuid
from collections.abc import Callable
from typing import Any

from starlette.routing import Route

from .dci import TXN_STATUS, Action, BadRequest, async_endpoint, items, sync_endpoint
from .state import State, iso
from .world import DISTRICTS, Household, Person

MAX_PAGE = 100
_OPERATORS: dict[str, Callable[[Any, Any], bool]] = {
    "eq": operator.eq,
    "gt": operator.gt,
    "lt": operator.lt,
    "ge": operator.ge,
    "le": operator.le,
    "in": lambda value, options: value in options,
}
_ID_TYPES = ("UIN", "PHONE", "HOUSEHOLD")


class QueryError(ValueError):
    """The search criteria can't be used. Carries the specification's reason code."""

    def __init__(self, message: str, code: str = "rjct.search_criteria.invalid"):
        super().__init__(message)
        self.code = code


def _identifier(kind: str, value: str) -> dict[str, str]:
    return {"@type": "Identifier", "identifier_type": kind, "identifier_value": value}


def _name(person: Person) -> dict[str, str]:
    return {"@type": "Name", "surname": person.surname, "given_name": person.given_name}


def _address(person: Person) -> dict[str, str]:
    return {
        "@type": "Address",
        "address_line1": f"Plot {int(person.household_id[3:])}",
        "locality": DISTRICTS[person.district],
        "region_code": person.district,
    }


def social_record(person: Person, household: Household) -> dict[str, Any]:
    """What the social registry holds. It never learns about deaths by itself."""
    record = {
        "@type": "spdci:SR_Person",
        "identifier": [_identifier("UIN", person.uin)],
        "name": _name(person),
        "birth_date": person.birth_date.isoformat(),
        "sex": person.sex,
        "address": [_address(person)],
        "phone_number": [person.phone],
        "email": [person.email],
        "is_disabled": person.is_disabled,
        "household_id": household.id,
        "poverty_score": household.poverty_score,
        "registration_date": person.registered_on.isoformat(),
    }
    if person.note:
        record["additional_info"] = [{"name": "caseworker_note", "value": person.note}]
    return record


def household_record(household: Household, people: dict[str, Person]) -> dict[str, Any]:
    members = [
        {
            "@type": "Member",
            "member_identifier": [_identifier("UIN", uin)],
            "demographic_info": {
                "@type": "SRPerson",
                "identifier": [_identifier("UIN", uin)],
                "name": _name(people[uin]),
                "sex": people[uin].sex,
                "birth_date": people[uin].birth_date.isoformat(),
            },
            "is_disabled": people[uin].is_disabled,
        }
        for uin in household.member_uins
    ]
    return {
        "@type": "spdci:Group",
        "group_identifier": [_identifier("HOUSEHOLD", household.id)],
        "group_type": "family",
        "poverty_score": household.poverty_score,
        "group_size": len(members),
        "group_head_info": next(m for m in members if _uin_of(m) == household.head_uin),
        "member_list": members,
    }


def _uin_of(member: dict[str, Any]) -> str:
    return member["member_identifier"][0]["identifier_value"]


def civil_record(person: Person) -> dict[str, Any]:
    record: dict[str, Any] = {
        "@type": "CRVS_Person",
        "identifier": [_identifier("UIN", person.uin)],
        "name": _name(person),
        "sex": person.sex,
        "birth_date": person.birth_date.isoformat(),
        "birth_place": {"name": DISTRICTS[person.district]},
    }
    if person.death_date:
        record["death_date"] = person.death_date.isoformat()
        record["death_place"] = {"name": DISTRICTS[person.district]}
    return record


class Registry:
    """One registry. kind is "social" or "civil"."""

    def __init__(self, state: State, kind: str):
        self.state, self.kind = state, kind
        self.reg_type = f"ns:org:RegistryType:{kind.capitalize()}"
        self._transactions: dict[str, dict[str, Any]] = {}
        state.on_reset(self._transactions.clear)

    # -- searching --------------------------------------------------------------

    def _attributes(self, person: Person) -> dict[str, Any]:
        """What a predicate may ask about, by name."""
        shared = {
            "UIN": person.uin,
            "given_name": person.given_name,
            "surname": person.surname,
            "name": person.name,
            "sex": person.sex,
            "birth_date": person.birth_date.isoformat(),
            "age": person.age,
            "region_code": person.district,
        }
        if self.kind == "civil":
            died = person.death_date.isoformat() if person.death_date else None
            return {**shared, "death_date": died, "is_deceased": died is not None}
        household = self.state.world.households[person.household_id]
        return {
            **shared,
            "phone_number": person.phone,
            "is_disabled": person.is_disabled,
            "household_id": household.id,
            "household_size": len(household.member_uins),
            "poverty_score": household.poverty_score,
            "registration_date": person.registered_on.isoformat(),
        }

    def _test(self, attributes: dict[str, Any], expression: Any) -> bool:
        if not isinstance(expression, dict):
            raise QueryError("Each expression must be an object")
        name, op = expression.get("attribute_name"), expression.get("operator")
        wanted = expression.get("attribute_value")
        if not isinstance(name, str) or name not in attributes:
            known = ", ".join(attributes)
            raise QueryError(f"Unknown attribute {name!r}. Use one of: {known}")
        if not isinstance(op, str) or op not in _OPERATORS:
            raise QueryError(f"Unknown operator {op!r}. Use one of: {', '.join(_OPERATORS)}")
        options = wanted if isinstance(wanted, list) else []
        if op == "in" and not options:
            raise QueryError("The operator 'in' needs a list of values")
        actual = attributes[name]
        if isinstance(actual, str) and isinstance(wanted, str):
            actual, wanted = actual.casefold(), wanted.casefold()
        elif isinstance(actual, str) and op == "in":
            actual, wanted = actual.casefold(), [str(option).casefold() for option in options]
        if actual is None and op != "eq":
            return False
        try:
            return _OPERATORS[op](actual, wanted)
        except TypeError:
            raise QueryError(f"{name} can't be compared with {wanted!r}") from None

    def _matches(self, person: Person, clauses: list[dict[str, Any]]) -> bool:
        """Clauses are joined with AND. Inside one, condition joins its two expressions."""
        attributes = self._attributes(person)
        for clause in clauses:
            result = self._test(attributes, clause.get("expression1"))
            condition, second = clause.get("condition"), clause.get("expression2")
            if second is not None:
                other = self._test(attributes, second)
                if condition == "and":
                    result = result and other
                elif condition == "or":
                    result = result or other
                elif condition == "not":
                    result = result and not other
                else:
                    raise QueryError("condition must be and, or, or not")
            if not result:
                return False
        return True

    def _by_identifier(self, query: dict[str, Any]) -> list[Person]:
        kind, value = str(query.get("type", "")).upper(), str(query.get("value", ""))
        people = self.state.world.people
        if kind == "UIN":
            return [people[value]] if value in people else []
        if kind == "PHONE" and self.kind == "social":
            digits = value.lstrip("+")
            return [p for p in people.values() if p.phone.lstrip("+") == digits]
        if kind == "HOUSEHOLD" and self.kind == "social":
            return [p for p in people.values() if p.household_id == value]
        raise QueryError(f"Unknown identifier type {kind!r}. Use one of: {', '.join(_ID_TYPES)}")

    def _find(self, criteria: dict[str, Any]) -> list[Person]:
        query_type, query = criteria.get("query_type"), criteria.get("query")
        if query_type == "idtype-value" and isinstance(query, dict):
            return self._by_identifier(query)
        if query_type == "predicate" and isinstance(query, list) and query:
            if not all(isinstance(clause, dict) for clause in query):
                raise QueryError("query must be a list of objects")
            numbers = [clause.get("seq_num") or 0 for clause in query]
            if not all(isinstance(number, (int, float)) for number in numbers):
                raise QueryError("seq_num must be a number")
            clauses = sorted(query, key=lambda clause: clause.get("seq_num") or 0)
            return [p for p in self.state.world.people.values() if self._matches(p, clauses)]
        if query_type == "expression":
            raise QueryError("pocketdpi supports query_type idtype-value and predicate")
        raise QueryError("query_type and query don't fit together")

    def _sort(self, people: list[Person], sort: Any) -> list[Person]:
        if not isinstance(sort, list):
            raise QueryError("sort must be a list", "rjct.sort.invalid")
        for rule in reversed(sort):
            name = str(rule.get("attribute_name")) if isinstance(rule, dict) else ""
            if not isinstance(rule, dict) or (people and name not in self._attributes(people[0])):
                raise QueryError(f"Can't sort by {name!r}", "rjct.sort.invalid")
            descending = rule.get("sort_order") == "desc"
            people = sorted(
                people,
                key=lambda p: ((v := self._attributes(p)[name]) is not None, v),
                reverse=descending,
            )
        return people

    def _page(self, records: list[Any], page: Any) -> tuple[list[Any], dict[str, int]]:
        page = page or {"page_size": 20}
        try:
            size, number = int(page["page_size"]), int(page.get("page_number") or 1)
        except (KeyError, TypeError, ValueError):
            raise QueryError(
                "pagination needs a numeric page_size", "rjct.pagination.invalid"
            ) from None
        if not 1 <= size <= MAX_PAGE or number < 1:
            raise QueryError(
                f"page_size must be 1 to {MAX_PAGE} and page_number 1 or more",
                "rjct.pagination.invalid",
            )
        start = (number - 1) * size
        info = {"page_size": size, "page_number": number, "total_count": len(records)}
        return records[start : start + size], info

    def _answer(self, request: dict[str, Any]) -> dict[str, Any]:
        criteria = request["search_criteria"]
        answer: dict[str, Any] = {"reference_id": request["reference_id"], "timestamp": iso()}
        try:
            if not isinstance(criteria, dict):
                raise QueryError("search_criteria must be an object")
            if criteria.get("reg_type", self.reg_type) != self.reg_type:
                raise QueryError(f"This registry only holds {self.reg_type}")
            people = self._find(criteria)
            if criteria.get("sort"):
                people = self._sort(people, criteria["sort"])
            world = self.state.world
            if criteria.get("response_entity") == "Group" and self.kind == "social":
                ids = dict.fromkeys(person.household_id for person in people)
                found: list[Any] = [world.households[household_id] for household_id in ids]
                page, info = self._page(found, criteria.get("pagination"))
                record_type = "spdci-extensions-dci:Group"
                records = [household_record(household, world.people) for household in page]
            else:
                page, info = self._page(people, criteria.get("pagination"))
                record_type = criteria.get("reg_record_type") or "spdci-extensions-dci:Person"
                records = [
                    civil_record(p)
                    if self.kind == "civil"
                    else social_record(p, world.households[p.household_id])
                    for p in page
                ]
        except QueryError as error:
            return {
                **answer,
                "status": "rjct",
                "status_reason_code": error.code,
                "status_reason_message": str(error),
            }
        return {
            **answer,
            "status": "succ",
            "data": {
                "version": "1.0.0",
                "reg_type": self.reg_type,
                "reg_record_type": record_type,
                "reg_records": records,
            },
            "pagination": info,
            "locale": "eng",
        }

    def search(self, message: dict[str, Any]) -> dict[str, Any]:
        requests = items(
            message, "search_request", ("reference_id", "timestamp", "search_criteria")
        )
        result = {
            "transaction_id": message["transaction_id"],
            "correlation_id": uuid.uuid4().hex,
            "search_response": [self._answer(request) for request in requests],
        }
        self._transactions[message["transaction_id"]] = result
        return result

    # -- status -----------------------------------------------------------------

    def status(self, message: dict[str, Any]) -> dict[str, Any]:
        result = find_transaction(message, self._transactions, "search_response")
        return {
            "transaction_id": message["transaction_id"],
            "correlation_id": uuid.uuid4().hex,
            "txnstatus_response": {"txn_type": "search", "txn_status": result},
        }

    def routes(self) -> list[Route]:
        base, post, search = f"/{self.kind}/registry", ["POST"], Action.named("search")
        return [
            Route(f"{base}/sync/search", sync_endpoint(search, self.search, "search_response"),
                  methods=post),
            Route(f"{base}/search",
                  async_endpoint(self.state, search, self.search, "search_response"),
                  methods=post),
            Route(f"{base}/sync/txn/status", sync_endpoint(TXN_STATUS, self.status),
                  methods=post),
            Route(f"{base}/txn/status", async_endpoint(self.state, TXN_STATUS, self.status),
                  methods=post),
        ]  # fmt: skip


def find_transaction(
    message: dict[str, Any], transactions: dict[str, dict[str, Any]], list_key: str
) -> dict[str, Any]:
    """Look up an earlier call by transaction id, correlation id or reference ids."""
    request = message.get("txnstatus_request")
    if not isinstance(request, dict):
        raise BadRequest("message.txnstatus_request must be an object")
    kind, value = request.get("attribute_type"), request.get("attribute_value")
    if kind == "transaction_id" and isinstance(value, str) and value in transactions:
        return transactions[value]
    if kind == "correlation_id":
        for result in transactions.values():
            if result["correlation_id"] == value:
                return result
    if kind == "reference_id_list" and isinstance(value, list):
        wanted = set(map(str, value))
        for result in transactions.values():
            hits = [entry for entry in result[list_key] if entry["reference_id"] in wanted]
            if hits:
                return {**result, list_key: hits}
    raise BadRequest(f"Nothing is known about that {kind}", "err.request.not_found", 404)
