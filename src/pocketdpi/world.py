"""The made-up country behind the APIs.

Every person, number and address here is invented. National IDs all start with
9 and phone numbers use +999, a country code that is not assigned to anyone, so
nothing in this file can match a real person or reach a real phone.

The first eleven people are test people: they never change, and each of them
behaves in one particular way. The rest are generated from the seed.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

TODAY = date(2026, 6, 1)  # the country's fixed "today", so ages never drift

DISTRICTS = {
    "NV": "Northvale",
    "EM": "Eastmoor",
    "SB": "Southbank",
    "WH": "Westhaven",
    "CR": "Cedar Ridge",
}
BANKS = {"bluebank": "Blue Bank", "greenwallet": "Green Wallet", "treasury": "State Treasury"}
TREASURY = "account:relief-fund@treasury"

_GIVEN = {
    "female": (
        "Aisha Ana Chipo Elif Esther Fatou Hana Ines Kavya Leila Linh Mariam Mele Nadia Ngozi "
        "Paula Rosa Salma Siti Thandi Uma Wairimu Yara Zainab"
    ).split(),
    "male": (
        "Abdul Arjun Bilal Carlos David Emeka Farid Haruto Ivan Jamal Kofi Luis Mateo Minh Musa "
        "Omar Pedro Ravi Samuel Tariq Themba Viktor Yusuf Zoran"
    ).split(),
}
_SURNAMES = (
    "Abebe Ahmed Alves Banda Castro Chanda Cruz Das Fernando Gomez Haddad Ibrahim Juma Kamara "
    "Khan Lopez Mbeki Mensah Moyo Nguyen Okafor Osei Perera Quispe Rahman Santos Silva Tadesse "
    "Tran Vargas Wong Yilmaz Zulu"
).split()

_VERHOEFF_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
    [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
    [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_VERHOEFF_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
    [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
    [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]


def _verhoeff(digits: str) -> int:
    check = 0
    for position, digit in enumerate(reversed(digits)):
        check = _VERHOEFF_D[check][_VERHOEFF_P[position % 8][int(digit)]]
    return check


def make_uin(serial: int) -> str:
    """A ten-digit ID: 9, eight digits of serial number, one Verhoeff check digit."""
    body = f"9{serial:08d}"
    return next(body + str(digit) for digit in range(10) if _verhoeff(body + str(digit)) == 0)


def valid_uin(text: str) -> bool:
    return len(text) == 10 and text.isdigit() and text[0] == "9" and _verhoeff(text) == 0


@dataclass
class Account:
    fa: str
    owner_uin: str | None
    status: str = "active"  # or "closed"
    balance: Decimal = Decimal("0")
    limit: Decimal | None = None  # largest single credit the provider accepts
    settle_seconds: float = 0.0
    drop_callback: bool = False

    @property
    def fsp(self) -> str:
        return self.fa.partition("@")[2]


@dataclass
class Person:
    uin: str
    given_name: str
    surname: str
    sex: str
    birth_date: date
    district: str
    phone: str
    household_id: str
    registered_on: date
    is_disabled: bool = False
    death_date: date | None = None
    test_case: str | None = None  # what this test person is for
    note: str = ""  # the free-text remark a caseworker left

    @property
    def name(self) -> str:
        return f"{self.given_name} {self.surname}"

    @property
    def email(self) -> str:
        return f"{self.given_name}.{self.surname}.{self.uin[-4:]}@example.org".lower()

    @property
    def age(self) -> int:
        end = self.death_date or TODAY
        before_birthday = (end.month, end.day) < (self.birth_date.month, self.birth_date.day)
        return end.year - self.birth_date.year - before_birthday


@dataclass
class Household:
    id: str
    head_uin: str
    poverty_score: float  # 0 (poorest) to 100
    member_uins: list[str] = field(default_factory=list)


@dataclass
class World:
    """People, their households, their accounts, and the ID-to-account mapper."""

    people: dict[str, Person] = field(default_factory=dict)
    households: dict[str, Household] = field(default_factory=dict)
    accounts: dict[str, Account] = field(default_factory=dict)
    mapper: dict[str, str] = field(default_factory=dict)  # uin -> financial address

    def add(self, person: Person, poverty_score: float, account: Account | None) -> Person:
        self.people[person.uin] = person
        household = self.households.setdefault(
            person.household_id, Household(person.household_id, person.uin, poverty_score)
        )
        household.member_uins.append(person.uin)
        if account:
            self.accounts[account.fa] = account
            self.mapper[person.uin] = account.fa
        return person

    def by_phone(self, phone: str) -> Person | None:
        digits = phone.lstrip("+")
        return next((p for p in self.people.values() if p.phone.lstrip("+") == digits), None)

    def test_people(self) -> list[Person]:
        return [person for person in self.people.values() if person.test_case]


# name, sex, born, district, poverty score, what makes them special
_TEST_PEOPLE: list[dict[str, Any]] = [
    dict(who="Amina Diallo", sex="female", born="1988-03-14", district="NV", score=18.5,
         case="Everything works"),
    dict(who="Joseph Banda", sex="male", born="1975-11-02", district="EM", score=22.0,
         case="No account is linked to the ID", account=None),
    dict(who="Lucia Moreno", sex="female", born="1991-07-23", district="SB", score=31.0,
         case="The linked account is closed", account=dict(status="closed")),
    dict(who="Tomas Reyes", sex="male", born="1969-01-30", district="WH", score=27.5,
         case="The wallet refuses any payment above 100",
         account=dict(bank="greenwallet", limit=Decimal("100"))),
    dict(who="Grace Wanjiru", sex="female", born="1983-09-09", district="CR", score=12.0,
         case="Payments stay pending for 2 seconds, then succeed",
         account=dict(bank="greenwallet", settle_seconds=2.0)),
    dict(who="Ibrahim Sesay", sex="male", born="1948-05-17", district="NV", score=15.0,
         case="Has died: the civil registry knows, the social registry does not",
         died="2026-02-11"),
    dict(who="Maya Okoro", sex="female", born="1996-12-05", district="NV", score=24.0,
         case="Shares a name with someone in Eastmoor"),
    dict(who="Maya Okoro", sex="female", born="1962-04-21", district="EM", score=40.0,
         case="Shares a name with someone in Northvale"),
    dict(who="Sunita Rai", sex="female", born="1979-08-12", district="CR", score=19.0,
         case="Registered twice: this is the original record"),
    dict(who="Sunita Ray", sex="female", born="1979-08-12", district="CR", score=19.0,
         case="Registered twice: same birth date and phone as Sunita Rai", same_phone=True),
    dict(who="Daniel Fofana", sex="male", born="1985-02-27", district="SB", score=29.0,
         case="Payments succeed, but the callback never arrives",
         account=dict(drop_callback=True)),
]  # fmt: skip


def build_world(seed: int = 1, people: int = 200) -> World:
    """The same seed and size always give the same country."""
    world = World()
    world.accounts[TREASURY] = Account(TREASURY, None, balance=Decimal("1000000.00"))

    previous_phone = ""
    for index, spec in enumerate(_TEST_PEOPLE, start=1):
        given, surname = spec["who"].split()
        uin = make_uin(index)
        phone = previous_phone if spec.get("same_phone") else f"+9995550{index:04d}"
        previous_phone = phone
        options = spec.get("account", {})
        account = None
        if options is not None:
            options = dict(options)
            bank = options.pop("bank", "bluebank")
            account = Account(f"account:{100000 + index}@{bank}", uin, **options)
        world.add(
            Person(
                uin=uin,
                given_name=given,
                surname=surname,
                sex=spec["sex"],
                birth_date=date.fromisoformat(spec["born"]),
                district=spec["district"],
                phone=phone,
                household_id=f"HH-{index:05d}",
                registered_on=date(2025, 1, 15) + timedelta(days=index),
                death_date=date.fromisoformat(spec["died"]) if "died" in spec else None,
                test_case=spec["case"],
            ),
            spec["score"],
            account,
        )

    rng = random.Random(seed)
    serial = 1000
    while len(world.people) < people:
        serial += 1
        household_id = f"HH-{serial:05d}"
        surname = rng.choice(_SURNAMES)
        district = rng.choice(list(DISTRICTS))
        score = round(rng.triangular(0, 100, 35), 1)
        for member in range(rng.randint(1, 6)):
            if len(world.people) >= people:
                break
            serial += 1
            sex = rng.choice(("female", "male"))
            age_days = rng.randint(18 * 366, 85 * 365) if member < 2 else rng.randint(0, 17 * 365)
            uin = make_uin(serial)
            bank = rng.choice(("bluebank", "greenwallet"))
            account = (
                Account(f"account:{100000 + serial}@{bank}", uin)
                if member < 2 and rng.random() < 0.9
                else None
            )
            world.add(
                Person(
                    uin=uin,
                    given_name=rng.choice(_GIVEN[sex]),
                    surname=surname,
                    sex=sex,
                    birth_date=TODAY - timedelta(days=age_days),
                    district=district,
                    phone=f"+999555{serial:05d}",
                    household_id=household_id,
                    registered_on=date(2025, 1, 1) + timedelta(days=rng.randint(0, 480)),
                    is_disabled=rng.random() < 0.12,
                ),
                score,
                account,
            )
    return world
