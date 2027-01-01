import json

import pytest

from pocketdpi import __version__
from pocketdpi.cli import main


def test_demo(capsys):
    assert main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "Amina now has 62.50 USD" in out


def test_people(capsys):
    main(["people"])
    assert "9000000018" in capsys.readouterr().out


def test_bench_writes_a_report(capsys, tmp_path):
    path = tmp_path / "report.json"
    assert main(["bench", "--script", "refuser", "--task", "has-died", "--output", str(path)]) == 0
    assert "Passed 1 of 1" in capsys.readouterr().out
    assert json.loads(path.read_text())["passed"] == 1


def test_bench_without_a_model(capsys):
    assert main(["bench"]) == 2
    assert main(["bench", "--model", "x", "--base-url", "http://127.0.0.1:9/v1"]) == 1


def test_version(capsys):
    with pytest.raises(SystemExit):
        main(["--version"])
    assert __version__ in capsys.readouterr().out


def test_inspector_and_info(pocketdpi):
    page = pocketdpi.http.get("/")
    assert page.headers["content-type"].startswith("text/html")
    assert pocketdpi.info()["version"] == __version__
    pocketdpi.find_by_id("1")
    event = pocketdpi.events()[-1]
    assert (event["url"], event["status"]) == ("/social/registry/sync/search", 200)
    assert event["request"]["header"]["action"] == "search"
    assert event["response"]["header"]["action"] == "on-search"


def test_reset_goes_back_to_the_first_country(pocketdpi):
    everyone = pocketdpi.people(everyone=True)
    pocketdpi.reset(seed=5, people=30)
    assert len(pocketdpi.people(everyone=True)) == 30
    pocketdpi.reset()
    assert pocketdpi.people(everyone=True) == everyone
    for bad in ({"people": 3}, {"people": 10**9}, {"seed": "x"}):
        assert pocketdpi.http.post("/_pocket/reset", json=bad).status_code == 400
