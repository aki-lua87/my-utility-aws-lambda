"""Protocol and atomic DynamoDB persistence tests (moto, no live AWS calls)."""

import importlib.util
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

SOURCE = Path(__file__).resolve().parents[1] / "src/web_api/vrc-ranking"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, SOURCE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


protocol = load("protocol", "protocol.py")
api = load("vrc_ranking_app", "app.py")
WORLD = "wrld_dab8d6d0-fe65-4aa2-b54c-0c150e787648"
KEY = bytes(range(32)).hex()


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    monkeypatch.setenv("TABLE_NAME", "ranking-test")
    monkeypatch.setenv("CONFIG_PARAMETER", "/test/ranking")
    with mock_aws():
        client = boto3.client("dynamodb")
        client.create_table(
            TableName="ranking-test",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[{"AttributeName": "p_key", "AttributeType": "S"}, {"AttributeName": "s_key", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "p_key", "KeyType": "HASH"}, {"AttributeName": "s_key", "KeyType": "RANGE"}],
        )
        worlds = {WORLD: {"keys": {"k1": KEY}, "boards": {"hard_solo": {"order": "asc", "max_participants": 1}, "hard_multi": {"order": "asc"}, "points": {"order": "desc"}}}}
        boto3.client("ssm").put_parameter(Name="/test/ranking", Type="SecureString", Value=json.dumps({"worlds": worlds}))
        api._configuration = None
        api._ddb = client
        api._ssm = None
        yield worlds
        api._configuration = None
        api._ddb = None
        api._ssm = None


def record(**changes):
    return {
        "version": 1,
        "world_id": WORLD,
        "board_id": "hard_solo",
        "record_id": "a" * 32,
        "display_name": "テスト <name>",
        "score": 123456,
        "participant_count": 1,
        "completed_at": int(time.time()),
        "rules_version": 1,
        **changes,
    }


def payload(data):
    return protocol.encode(data, WORLD, "k1", KEY, bytes(range(8)))


def request(path, query):
    result = api.lambda_handler({"httpMethod": "GET", "resource": "/vrc/ranking/" + path, "queryStringParameters": query}, None)
    return result["statusCode"], json.loads(result["body"])


def test_reference_siphash_vectors():
    # Official SipHash-2-4 vectors for key 00..0f, messages of length 0..3.
    for size, expected in enumerate(["726fdb47dd0e0e31", "74f839c593dc67fd", "0d6c8009d9a94f5a", "85676696d7fb7e2d"]):
        assert protocol.siphash(bytes(range(size)), bytes(range(16)))[::-1].hex() == expected


def test_protocol_unicode_and_tamper(setup):
    data = record()
    encrypted = payload(data)
    assert data["display_name"] not in encrypted
    assert protocol.decode(encrypted, setup)[1] == data
    parts = encrypted.split(".")
    parts[4] = ("0" if parts[4][0] != "0" else "1") + parts[4][1:]
    assert request("submit", {"payload": ".".join(parts)})[0] == 400


def test_save_duplicate_and_conflict(setup):
    data = record()
    assert request("submit", {"payload": payload(data)})[1]["status"] == "saved"
    assert request("submit", {"payload": payload(data)})[1]["status"] == "duplicate"
    assert request("submit", {"payload": payload({**data, "score": 1})}) == (409, {"status": "error", "error": "record_id_conflict"})
    status, result = request("records", {"world_id": WORLD, "board_id": "hard_solo"})
    assert status == 200 and len(result["boards"][0]["records"]) == 1


def test_concurrent_resubmission(setup):
    token = payload(record())
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: request("submit", {"payload": token}), range(12)))
    assert all(status == 200 for status, _ in results)
    assert sum(body["status"] == "saved" for _, body in results) == 1
    assert len(request("records", {"world_id": WORLD, "board_id": "hard_solo"})[1]["boards"][0]["records"]) == 1


def test_multiple_records_same_name_and_sorted_boards(setup):
    for index in range(12):
        assert request("submit", {"payload": payload(record(record_id=f"{index:032x}", score=12000 - index * 1000))})[0] == 200
    request("submit", {"payload": payload(record(record_id="b" * 32, board_id="hard_multi", participant_count=4, score=999))})
    result = request("records", {"world_id": WORLD})[1]
    solo, multi, points = result["boards"]
    assert [row["score"] for row in solo["records"]] == list(range(1000, 11000, 1000))
    assert len({row["display_name"] for row in solo["records"]}) == 1
    assert multi["records"][0]["participant_count"] == 4 and points["records"] == []
    for index in range(3):
        request("submit", {"payload": payload(record(record_id=f"{index:032x}", board_id="points", score=index))})
    assert [row["score"] for row in request("records", {"world_id": WORLD, "board_id": "points"})[1]["boards"][0]["records"]] == [2, 1, 0]


@pytest.mark.parametrize(
    "changes",
    [
        {"score": -1},
        {"score": True},
        {"participant_count": 2},
        {"rules_version": 2},
        {"record_id": "bad"},
        {"completed_at": 1},
        {"completed_at": 4102444800},
        {"display_name": "x\ny"},
        {"world_id": "wrong"},
        {"board_id": "unknown"},
    ],
)
def test_invalid_records(setup, changes):
    assert request("submit", {"payload": payload(record(**changes))})[0] == 400


def test_bad_requests_and_empty_rankings(setup):
    for token in [None, "", "a" * 4097, "1.x.k1.00.00.00"]:
        assert request("submit", {"payload": token})[0] == 400
    assert request("records", {"world_id": "unknown"})[0] == 400
    assert request("records", {"world_id": WORLD, "limit": "51"})[0] == 400
    assert request("records", {"world_id": WORLD})[1]["boards"][0]["records"] == []
    assert api.lambda_handler({"httpMethod": "POST"}, None)["statusCode"] == 405


def test_world_isolation_and_authenticated_world_header(setup):
    second = "wrld_00000000-0000-0000-0000-000000000001"
    other_key = bytes(reversed(range(32))).hex()
    setup[second] = {"keys": {"k1": other_key}, "boards": {"hard_solo": {"order": "asc"}}}
    api._configuration = setup
    first_record = record()
    assert request("submit", {"payload": payload(first_record)})[0] == 200
    other_record = {**first_record, "world_id": second, "score": 42}
    token = protocol.encode(other_record, second, "k1", other_key, bytes(range(8)))
    assert request("submit", {"payload": token})[0] == 200
    assert request("records", {"world_id": WORLD})[1]["boards"][0]["records"][0]["score"] == 123456
    assert request("records", {"world_id": second})[1]["boards"][0]["records"][0]["score"] == 42
    assert request("submit", {"payload": payload(first_record).replace(WORLD, second)})[0] == 400


def test_retry_after_expiry_still_duplicate(setup, monkeypatch):
    data = record()
    assert request("submit", {"payload": payload(data)})[1]["status"] == "saved"
    monkeypatch.setattr(api.time, "time", lambda: data["completed_at"] + 700000)
    assert request("submit", {"payload": payload(data)})[1]["status"] == "duplicate"
    assert request("submit", {"payload": payload({**data, "record_id": "b" * 32})})[0] == 400


def test_ssm_client_reused_across_configuration_refresh(setup, monkeypatch):
    created = []
    real_client = boto3.client

    def counting_client(name, *args, **kwargs):
        created.append(name)
        return real_client(name, *args, **kwargs)

    monkeypatch.setattr(api.boto3, "client", counting_client)
    api.configuration()
    api._configuration_at = 0  # force the 60 s refresh
    api.configuration()
    assert created.count("ssm") == 1


def test_warm_up_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(api, "_configuration", None)
    monkeypatch.setattr(api, "db", lambda: (_ for _ in ()).throw(RuntimeError("no network")))
    api._warm_up()  # must not raise; the request path reports errors instead
