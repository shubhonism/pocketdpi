import httpx
import pytest


def predicate(name, operator, value, **rest):
    first = {"attribute_name": name, "operator": operator, "attribute_value": value}
    return {"expression1": first, **rest}


def names(answer):
    return [
        f"{r['name']['given_name']} {r['name']['surname']}" for r in answer["data"]["reg_records"]
    ]


def test_find_by_id(pocketdpi):
    amina = pocketdpi.person("Amina Diallo")
    record = pocketdpi.find_by_id(amina["uin"])
    assert record["name"] == {"@type": "Name", "surname": "Diallo", "given_name": "Amina"}
    assert pocketdpi.find_by_id("9999999999") is None


def test_predicates(pocketdpi):
    def search(*query, **more):
        return pocketdpi.search(query_type="predicate", query=list(query), **more)

    assert names(search(predicate("name", "eq", "maya okoro"))) == ["Maya Okoro"] * 2
    east = predicate("name", "eq", "Maya Okoro", condition="and",
                     expression2={"attribute_name": "region_code", "operator": "eq",
                                  "attribute_value": "EM"})  # fmt: skip
    assert search(east)["pagination"]["total_count"] == 1
    not_east = {**east, "condition": "not"}
    assert search(not_east)["data"]["reg_records"][0]["address"][0]["region_code"] == "NV"

    poor = search(
        predicate("poverty_score", "lt", 20, seq_num=1),
        predicate("age", "ge", 60, seq_num=2),
        sort=[{"attribute_name": "poverty_score", "sort_order": "desc"}],
        pagination={"page_size": 100},
    )
    scores = [record["poverty_score"] for record in poor["data"]["reg_records"]]
    assert scores == sorted(scores, reverse=True)
    assert scores and max(scores) < 20


def test_pages_cover_everyone_once(pocketdpi):
    seen = []
    for page in range(1, 6):
        answer = pocketdpi.search(
            query_type="predicate",
            query=[predicate("age", "ge", 0)],
            pagination={"page_size": 40, "page_number": page},
        )
        seen += [r["identifier"][0]["identifier_value"] for r in answer["data"]["reg_records"]]
    assert len(seen) == len(set(seen)) == answer["pagination"]["total_count"] == 200


def test_households(pocketdpi):
    answer = pocketdpi.search(
        query_type="predicate",
        query=[predicate("household_size", "ge", 4)],
        response_entity="Group",
        pagination={"page_size": 100},
    )
    groups = answer["data"]["reg_records"]
    assert groups
    for group in groups:
        assert group["group_size"] == len(group["member_list"]) >= 4


def test_only_the_civil_registry_knows_about_a_death(pocketdpi):
    uin = pocketdpi.person("Ibrahim Sesay")["uin"]
    assert "death_date" not in pocketdpi.find_by_id(uin, "social")
    assert pocketdpi.find_by_id(uin, "civil")["death_date"] == "2026-02-11"


@pytest.mark.parametrize(
    ("criteria", "code"),
    [
        ({"query_type": "predicate", "query": [predicate("shoe_size", "eq", 4)]},
         "rjct.search_criteria.invalid"),
        ({"query_type": "predicate", "query": [predicate("age", "lt", "old")]},
         "rjct.search_criteria.invalid"),
        ({"query_type": "predicate", "query": [predicate("name", "in", "Amina")]},
         "rjct.search_criteria.invalid"),
        ({"query_type": "expression", "query": {"type": "x", "value": {}}},
         "rjct.search_criteria.invalid"),
        ({"query_type": "idtype-value", "query": {"type": "SHOE", "value": "4"}},
         "rjct.search_criteria.invalid"),
        ({"query_type": "idtype-value", "query": {"type": "UIN", "value": "1"},
          "pagination": {"page_size": 5000}}, "rjct.pagination.invalid"),
        ({"query_type": "predicate", "query": [predicate("age", "ge", 0)],
          "sort": [{"attribute_name": "shoe_size"}]}, "rjct.sort.invalid"),
    ],
)  # fmt: skip
def test_bad_searches_are_rejected_with_the_right_code(pocketdpi, criteria, code):
    answer = pocketdpi.search(**criteria)
    assert answer["status"] == "rjct"
    assert answer["status_reason_code"] == code


def test_async_search_calls_back(pocketdpi, listener):
    request = {
        "reference_id": "r1",
        "timestamp": "2026-06-01T10:00:00Z",
        "search_criteria": {
            "query_type": "idtype-value",
            "query": {"type": "UIN", "value": pocketdpi.person("Amina Diallo")["uin"]},
        },
    }
    message = {"transaction_id": "t1", "search_request": [request]}
    ack = pocketdpi.call("/social/registry/search", "search", message, listener.url + "/cb")
    assert ack["message"]["ack_status"] == "ACK"
    callback = listener.wait("POST", "/cb/on-search")["body"]
    assert callback["header"]["action"] == "on-search"
    assert callback["message"]["correlation_id"] == ack["message"]["correlation_id"]
    assert callback["message"]["search_response"][0]["status"] == "succ"

    status = pocketdpi.call(
        "/social/registry/sync/txn/status",
        "txn-status",
        {
            "txnstatus_request": {
                "reference_id": "s1",
                "txn_type": "search",
                "attribute_type": "transaction_id",
                "attribute_value": "t1",
            }
        },
    )
    assert status["header"]["action"] == "txn-on-status"
    found = status["message"]["txnstatus_response"]["txn_status"]["search_response"]
    assert found[0]["reference_id"] == "r1"


def test_envelope_mistakes(pocketdpi):
    path = "/social/registry/sync/search"
    http = pocketdpi.http
    assert http.post(path, content=b"{nope").status_code == 400
    assert http.post(path, json=[1]).status_code == 400
    assert http.post(path, json={"header": {}, "message": {}}).status_code == 400
    header = {"message_id": "1", "message_ts": "yesterday", "action": "search",
              "sender_id": "me", "total_count": 1}  # fmt: skip
    body = {"header": header, "message": {"transaction_id": "1", "search_request": []}}
    assert http.post(path, json=body).json()["header"]["status_reason_code"] == (
        "rjct.message_ts.invalid"
    )
    header["message_ts"], header["action"] = "2026-06-01T10:00:00Z", "dance"
    assert http.post(path, json=body).json()["header"]["status_reason_code"] == (
        "rjct.action.invalid"
    )
    # An asynchronous call with nowhere to call back gets an ERR ack.
    header["action"] = "search"
    ack = http.post("/social/registry/search", json=body).json()["message"]
    assert (ack["ack_status"], ack["error"]["code"]) == ("ERR", "err.sender_uri.invalid")


def test_strict_mode_needs_a_token():
    from pocketdpi.client import Pocket
    from pocketdpi.server import running
    from pocketdpi.state import Settings

    with running(Settings(strict=True)) as pocket:
        uin = pocket.person("Amina Diallo")["uin"]
        with pytest.raises(httpx.HTTPStatusError, match="401"):
            pocket.find_by_id(uin)
        form = {"grant_type": "client_credentials", "client_id": "demo-system"}
        assert pocket.http.post("/oauth2/client/token", data=form).status_code == 401
        form["client_secret"] = "demo-secret"
        token = pocket.http.post("/oauth2/client/token", data=form).json()["access_token"]
        with Pocket(pocket.url, token=token) as allowed:
            assert allowed.find_by_id(uin)
