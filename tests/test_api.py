import json

import pytest

import app as app_module
import db
import engine


@pytest.fixture()
def client(tmp_path):
    database = str(tmp_path / "test.sqlite3")
    application = app_module.create_app({"TESTING": True, "DATABASE": database})
    with application.test_client() as test_client:
        yield test_client


def sample_payload():
    return app_module.sample_payload()


def create(client, payload=None):
    payload = payload or sample_payload()
    response = client.post("/api/scenarios", json=payload)
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def liquidate(client, scenario_id, body):
    return client.post(f"/api/scenarios/{scenario_id}/liquidations", json=body)


def base_liquidation(**overrides):
    body = {
        "order_no": "LQ-20261129-001",
        "direction": "long",
        "lots": 500,
        "mark_price": 10400,
        "bankruptcy_price": 9600,
    }
    body.update(overrides)
    return body


# ---------- 基础接口 ----------


def test_index_page_renders(client):
    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "离线减仓台" in html
    assert "办理穿仓单" in html


def test_sample_api(client):
    response = client.get("/api/samples")
    assert response.status_code == 200
    sample = response.get_json()["sample"]
    assert sample["symbol"]
    assert sample["accounts"] and sample["orders"]


def test_create_and_fetch_scenario(client):
    snapshot = create(client)
    assert snapshot["scenario"]["symbol"] == "BTCUSDT-PERP"
    assert len(snapshot["accounts"]) == 6
    assert snapshot["orders"][0]["seq"] == 1
    assert snapshot["orders"][0]["side"] == "long"  # 方向继承账户
    assert snapshot["receipts"] == []

    response = client.get(f"/api/scenarios/{snapshot['scenario']['id']}")
    assert response.status_code == 200
    assert response.get_json()["accounts"] == snapshot["accounts"]


def test_create_rejects_invalid_accounts(client):
    payload = sample_payload()
    payload["accounts"][0]["qty"] = "abc"
    response = client.post("/api/scenarios", json=payload)
    assert response.status_code == 400
    assert response.get_json()["field"] == "qty"


def test_create_rejects_order_over_position(client):
    payload = sample_payload()
    payload["orders"].append({"account_no": 1002, "qty": 1})
    response = client.post("/api/scenarios", json=payload)
    assert response.status_code == 400
    assert "超过持仓" in response.get_json()["message"]


def test_create_rejects_unknown_order_account(client):
    payload = sample_payload()
    payload["orders"].append({"account_no": 9999, "qty": 1})
    response = client.post("/api/scenarios", json=payload)
    assert response.status_code == 400
    assert response.get_json()["field"] == "account_no"


def test_create_rejects_duplicate_or_empty_accounts(client):
    duplicated = sample_payload()
    duplicated["accounts"].append(dict(duplicated["accounts"][0]))
    response = client.post("/api/scenarios", json=duplicated)
    assert response.status_code == 400
    assert response.get_json()["field"] == "account_no"

    empty = sample_payload()
    empty["accounts"] = []
    assert client.post("/api/scenarios", json=empty).status_code == 400


def test_create_rejects_fractional_numbers(client):
    payload = sample_payload()
    payload["accounts"][0]["open_price"] = 10500.5
    response = client.post("/api/scenarios", json=payload)
    assert response.status_code == 400
    assert response.get_json()["field"] == "open_price"

    payload = sample_payload()
    payload["orders"][0]["qty"] = 1.5
    response = client.post("/api/scenarios", json=payload)
    assert response.status_code == 400
    assert response.get_json()["field"] == "qty"


def test_missing_scenario_returns_404(client):
    response = client.get("/api/scenarios/99999")
    assert response.status_code == 404
    response = liquidate(client, 99999, base_liquidation())
    assert response.status_code == 404


# ---------- 办理穿仓单 ----------


def test_liquidation_filled_updates_position_and_orders(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    response = liquidate(client, scenario_id, base_liquidation())
    assert response.status_code == 200
    receipt = response.get_json()
    assert receipt["status"] == "filled"
    assert receipt["receipt_no"] == 1
    assert receipt["filled"] == 500
    assert sum(row["reduced"] for row in receipt["reductions"]) == 500

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    positions = {row["account_no"]: row["qty"] for row in current["accounts"]}
    assert positions[1001] == 100
    assert positions[1002] == 100
    assert positions[1005] == 600  # 多头未动

    orders = {row["seq"]: row["qty"] for row in current["orders"]}
    assert orders[4] == 100  # 由 300 缩到 100
    assert len(current["receipts"]) == 1


def test_liquidation_shortage_leaves_book_untouched(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    response = liquidate(client, scenario_id, base_liquidation(lots=900))
    assert response.status_code == 200
    receipt = response.get_json()
    assert receipt["status"] == "shortage"
    assert receipt["gap"] == 200
    assert receipt["reductions"] == []
    assert receipt["order_changes"] == []

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert current["accounts"] == snapshot["accounts"]
    assert current["orders"] == snapshot["orders"]
    assert len(current["receipts"]) == 1


def test_idempotent_replay_returns_first_receipt(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    body = base_liquidation()

    first = liquidate(client, scenario_id, body)
    assert first.status_code == 200
    first_receipt = first.get_json()
    assert not first.headers.get("X-Idempotent-Replay")

    after_first = client.get(f"/api/scenarios/{scenario_id}").get_json()

    second = liquidate(client, scenario_id, body)
    assert second.status_code == 200
    assert second.get_json() == first_receipt
    assert second.headers.get("X-Idempotent-Replay") == "true"

    # 重放不得二次扣减或新增回执。
    after_second = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert after_second["accounts"] == after_first["accounts"]
    assert after_second["orders"] == after_first["orders"]
    assert len(after_second["receipts"]) == 1


def test_replay_after_other_orders_still_returns_first(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    first = liquidate(client, scenario_id, base_liquidation()).get_json()
    second = liquidate(
        client, scenario_id, base_liquidation(order_no="LQ-20261129-002", lots=50)
    )
    assert second.status_code == 200
    replay = liquidate(client, scenario_id, base_liquidation())
    assert replay.status_code == 200
    assert replay.get_json() == first
    assert replay.headers.get("X-Idempotent-Replay") == "true"


def test_same_order_no_with_changed_content_rejected(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    assert liquidate(client, scenario_id, base_liquidation()).status_code == 200

    changed = liquidate(
        client, scenario_id, base_liquidation(lots=400)
    )
    assert changed.status_code == 409
    assert changed.get_json()["error"] == "order_no_conflict"

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert len(current["receipts"]) == 1


def test_order_no_scoped_per_scenario(client):
    first = create(client)
    second = create(client)
    a = liquidate(client, first["scenario"]["id"], base_liquidation())
    b = liquidate(client, second["scenario"]["id"], base_liquidation())
    assert a.status_code == b.status_code == 200
    assert a.get_json()["scenario_id"] != b.get_json()["scenario_id"]


def test_liquidation_validation_errors(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    for field, body in [
        ("order_no", base_liquidation(order_no="")),
        ("direction", base_liquidation(direction="up")),
        ("lots", base_liquidation(lots=0)),
        ("lots", base_liquidation(lots="1.5")),
        ("mark_price", base_liquidation(mark_price=-1)),
        ("bankruptcy_price", base_liquidation(bankruptcy_price="x")),
    ]:
        response = liquidate(client, scenario_id, body)
        assert response.status_code == 400, (field, response.get_json())
        assert response.get_json()["field"] == field

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert current["receipts"] == []


def test_integer_strings_accepted(client):
    snapshot = create(client)
    receipt = liquidate(
        client,
        snapshot["scenario"]["id"],
        base_liquidation(lots="500", mark_price="10400", bankruptcy_price="9600"),
    ).get_json()
    assert receipt["status"] == "filled"
    assert receipt["lots"] == 500


# ---------- 持久化 ----------


def test_data_survives_app_restart(tmp_path):
    database = str(tmp_path / "restart.sqlite3")
    application = app_module.create_app({"TESTING": True, "DATABASE": database})
    with application.test_client() as test_client:
        snapshot = create(test_client)
        scenario_id = snapshot["scenario"]["id"]
        receipt = liquidate(test_client, scenario_id, base_liquidation()).get_json()

    restarted = app_module.create_app({"TESTING": True, "DATABASE": database})
    with restarted.test_client() as test_client:
        current = test_client.get(f"/api/scenarios/{scenario_id}").get_json()
        assert len(current["receipts"]) == 1
        assert current["receipts"][0] == receipt
        assert any(row["account_no"] == 1001 and row["qty"] == 100 for row in current["accounts"])
        replay = liquidate(test_client, scenario_id, base_liquidation())
        assert replay.get_json() == receipt
        assert replay.headers.get("X-Idempotent-Replay") == "true"


def test_receipts_are_stored_in_sqlite(tmp_path):
    database = str(tmp_path / "raw.sqlite3")
    application = app_module.create_app({"TESTING": True, "DATABASE": database})
    with application.test_client() as test_client:
        snapshot = create(test_client)
        liquidate(test_client, snapshot["scenario"]["id"], base_liquidation())

    conn = db.connect(database)
    try:
        rows = conn.execute("SELECT order_no, request_hash, response_json FROM receipts").fetchall()
        assert len(rows) == 1
        assert rows[0]["order_no"] == "LQ-20261129-001"
        assert len(rows[0]["request_hash"]) == 64
        assert json.loads(rows[0]["response_json"])["status"] == "filled"
    finally:
        conn.close()


def test_failed_liquidation_rolls_back(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]

    # 让方案生成阶段抛错（此时事务已开启但尚未写入），验证整单回滚：
    # 账户、挂单、回执均保持原样。
    original = engine.plan_liquidation

    def exploding_plan(*args, **kwargs):
        raise RuntimeError("boom")

    db.engine.plan_liquidation = exploding_plan
    try:
        with pytest.raises(RuntimeError):
            liquidate(client, scenario_id, base_liquidation())
    finally:
        db.engine.plan_liquidation = original

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert current["accounts"] == snapshot["accounts"]
    assert current["orders"] == snapshot["orders"]
    assert current["receipts"] == []


def test_partial_write_failure_rolls_back_everything(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]

    # 让第二户（1002）的仓位更新在触发器里失败；第一户 1001 已更新，
    # 验证事务把已写入的部分一并回滚，且不留下回执。
    conn = db.connect(client.application.config["DATABASE"])
    try:
        conn.executescript(
            """
            CREATE TRIGGER fail_second_account
            BEFORE UPDATE OF qty ON accounts
            WHEN NEW.account_no = 1002
            BEGIN
                SELECT RAISE(ABORT, 'boom');
            END;
            """
        )
    finally:
        conn.close()

    with pytest.raises(Exception):
        liquidate(client, scenario_id, base_liquidation())

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert current["accounts"] == snapshot["accounts"]
    assert current["orders"] == snapshot["orders"]
    assert current["receipts"] == []


def test_two_scenarios_are_isolated(client):
    first = create(client)
    second = create(client)
    liquidate(client, first["scenario"]["id"], base_liquidation())
    other = client.get(f"/api/scenarios/{second['scenario']['id']}").get_json()
    assert other["receipts"] == []
    assert other["accounts"] == second["accounts"]


def test_list_scenarios_counts(client):
    create(client)
    listed = client.get("/api/scenarios").get_json()["scenarios"]
    assert len(listed) == 1
    assert listed[0]["account_count"] == 6
    assert listed[0]["receipt_count"] == 0


def test_sample_flow_end_to_end(client):
    """样例演练：足额减仓 -> 再次办理 -> 重放 -> 改内容退回。"""
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    body = base_liquidation(order_no="LQ-E2E", lots=700, mark_price=10400)

    receipt = liquidate(client, scenario_id, body).get_json()
    assert receipt["status"] == "filled"
    assert receipt["gap"] == 0
    assert receipt["filled"] == 700
    # 减到 0 的账户，其挂单必须撤销。
    cancelled = {row["seq"] for row in receipt["order_changes"] if row["action"] == "cancelled"}
    assert cancelled == {2, 4}

    orders = client.get(f"/api/scenarios/{scenario_id}").get_json()["orders"]
    assert {row["seq"] for row in orders} == {1, 3, 5}

    replay = liquidate(client, scenario_id, body)
    assert replay.get_json() == receipt
    conflict = liquidate(client, scenario_id, dict(body, lots=600))
    assert conflict.status_code == 409
