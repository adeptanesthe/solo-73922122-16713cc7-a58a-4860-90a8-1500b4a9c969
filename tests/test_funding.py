import random

import pytest

import app as app_module
import db
import engine


# ---------- 单户费额与符号 ----------


def test_funding_fee_floors_to_whole_cent():
    # 10 手 × 10400 分 × 10bp / 10000 = 104.00 分。
    assert engine.funding_fee(10, 10400, 10) == 104
    # 1 × 999 × 1 = 999 / 10000 = 0.0999 分，舍去不足一分。
    assert engine.funding_fee(1, 999, 1) == 0
    # 3 × 1001 × 33 = 99099 / 10000 = 9.9099 -> 9。
    assert engine.funding_fee(3, 1001, 33) == 9
    # 绝对值：负费率费额为正。
    assert engine.funding_fee(10, 10400, -10) == 104
    assert engine.funding_fee(10, 10400, 0) == 0


def test_funding_amount_signs():
    # 正费率：多头付（负），空头收（正）。
    assert engine.funding_amount("long", 104, 10) == -104
    assert engine.funding_amount("short", 104, 10) == 104
    # 负费率反向。
    assert engine.funding_amount("long", 104, -10) == 104
    assert engine.funding_amount("short", 104, -10) == -104
    # 零费率不产生收付。
    assert engine.funding_amount("long", 0, 0) == 0
    assert engine.funding_amount("short", 104, 0) == 0


def test_plan_funding_offsets_to_zero():
    positions = [(1, "long", 10), (2, "short", 5), (3, "long", 0)]
    plan = engine.plan_funding(positions, 1000, 10)
    # 1 户：10*1000*10/10000 = 10，多头付 -10。
    # 2 户：5*1000*10/10000 = 5，空头收 +5。
    # 3 户仓位 0，不产生分录。
    assert [entry["account_no"] for entry in plan["entries"]] == [1, 2]
    assert plan["entries"][0]["amount"] == -10
    assert plan["entries"][1]["amount"] == 5
    assert plan["net_amount"] == -5
    assert plan["clearing_amount"] == 5
    assert plan["total_fee"] == 15
    assert sum(entry["amount"] for entry in plan["entries"]) + plan["clearing_amount"] == 0


def test_plan_funding_per_account_floor_keeps_books_balanced():
    # 逐户先取整再由清算账户吸收差额：3 户各 1 手、费率 1bp，
    # 每户 999//10000 = 0，净额 0，清算差额 0。
    plan = engine.plan_funding([(1, "short", 1), (2, "short", 1), (3, "short", 1)], 999, 1)
    assert [entry["fee"] for entry in plan["entries"]] == [0, 0, 0]
    assert plan["net_amount"] == 0
    assert plan["clearing_amount"] == 0


def test_plan_funding_conserves_value_randomly():
    rng = random.Random(20261130)
    for _ in range(2000):
        count = rng.randint(1, 8)
        positions = [
            (
                rng.randint(1, 60),
                rng.choice(engine.SIDES),
                rng.randint(0, 5000),
            )
            for _ in range(count)
        ]
        # 去重账户号，模拟真实账面。
        unique = {}
        for account_no, side, qty in positions:
            unique[account_no] = (account_no, side, qty)
        positions = list(unique.values())
        price = rng.randint(0, 200_000)
        rate = rng.randint(-500, 500)

        plan = engine.plan_funding(positions, price, rate)
        expected = 0
        for account_no, side, qty in positions:
            if qty <= 0:
                continue
            fee = (qty * price * abs(rate)) // 10000
            if rate > 0:
                amount = -fee if side == "long" else fee
            elif rate < 0:
                amount = fee if side == "long" else -fee
            else:
                amount = 0
            expected += amount
        assert plan["net_amount"] == expected
        assert plan["clearing_amount"] == -expected
        total = sum(entry["amount"] for entry in plan["entries"]) + plan["clearing_amount"]
        assert total == 0
        assert all(entry["fee"] >= 0 for entry in plan["entries"])


def test_normalize_funding_validation():
    base = {
        "period_no": "20261130-01",
        "settle_price": "10400",
        "rate_bps": "-7",
        "cutoff_type": "opening",
    }
    request = engine.normalize_funding(base)
    assert request.period_no == "20261130-01"
    assert request.settle_price == 10400
    assert request.rate_bps == -7
    assert request.cutoff_receipt_no is None

    with_receipt = engine.normalize_funding(
        dict(base, cutoff_type="receipt", cutoff_receipt_no="3")
    )
    assert with_receipt.cutoff_receipt_no == 3

    for field, payload in [
        ("period_no", dict(base, period_no=" ")),
        ("period_no", dict(base, period_no=1.5)),
        ("settle_price", dict(base, settle_price=-1)),
        ("settle_price", dict(base, settle_price="10.5")),
        ("rate_bps", dict(base, rate_bps="abc")),
        ("cutoff_type", dict(base, cutoff_type="midnight")),
        ("cutoff_receipt_no", dict(base, cutoff_type="receipt")),
        ("cutoff_receipt_no", dict(base, cutoff_type="receipt", cutoff_receipt_no=0)),
    ]:
        with pytest.raises(engine.ValidationError) as excinfo:
            engine.normalize_funding(payload)
        assert excinfo.value.field == field


# ---------- 接口与交错场景 ----------


@pytest.fixture()
def client(tmp_path):
    database = str(tmp_path / "funding.sqlite3")
    application = app_module.create_app({"TESTING": True, "DATABASE": database})
    with application.test_client() as test_client:
        yield test_client


def create(client):
    response = client.post("/api/scenarios", json=app_module.sample_payload())
    assert response.status_code == 201, response.get_json()
    return response.get_json()


def liquidate(client, scenario_id, **overrides):
    body = {
        "order_no": "LQ-1",
        "direction": "long",
        "lots": 500,
        "mark_price": 10400,
        "bankruptcy_price": 9600,
    }
    body.update(overrides)
    return client.post(f"/api/scenarios/{scenario_id}/liquidations", json=body)


def fund(client, scenario_id, **overrides):
    body = {
        "period_no": "P-1",
        "settle_price": 10000,
        "rate_bps": 10,
        "cutoff_type": "opening",
    }
    body.update(overrides)
    return client.post(f"/api/scenarios/{scenario_id}/funding", json=body)


def test_funding_period_persists_entries_and_clearing(client, tmp_path):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    response = fund(client, scenario_id)
    assert response.status_code == 201, response.get_json()
    period = response.get_json()
    assert period["period_id"] == 1
    assert period["account_count"] == 6
    assert period["cutoff_type"] == "opening"
    assert period["cutoff_receipt_no"] is None

    # 样例开场仓位：空 400/300/500/200，多 600/150；费率 +10bp、计费价 10000。
    # 每手费额 = 10000 × 10 / 10000 = 10 分；空头收、多头付。
    by_no = {entry["account_no"]: entry for entry in period["entries"] if entry["kind"] == "account"}
    assert by_no[1001]["fee"] == 4000 and by_no[1001]["amount"] == 4000
    assert by_no[1003]["amount"] == 5000
    assert by_no[1005]["fee"] == 6000 and by_no[1005]["amount"] == -6000
    assert by_no[1006]["amount"] == -1500
    clearing = [entry for entry in period["entries"] if entry["kind"] == "clearing"]
    assert len(clearing) == 1
    assert clearing[0]["amount"] == period["clearing_amount"]
    assert sum(entry["amount"] for entry in period["entries"]) == 0

    # 网站读取的分录来自 SQLite，且出现在演练快照中。
    listed = client.get(f"/api/scenarios/{scenario_id}/funding").get_json()["periods"]
    assert listed == [period]
    snapshot_after = client.get(f"/api/scenarios/{scenario_id}").get_json()
    assert snapshot_after["funding_periods"] == [period]

    conn = db.connect(client.application.config["DATABASE"])
    try:
        rows = conn.execute(
            "SELECT kind, fee, amount FROM funding_entries WHERE scenario_id = ? ORDER BY line_no",
            (scenario_id,),
        ).fetchall()
        assert len(rows) == 7
        assert sum(row["amount"] for row in rows) == 0
    finally:
        conn.close()


def test_opening_cutoff_ignores_later_liquidations(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    before = fund(client, scenario_id, period_no="P-OPEN").get_json()

    assert liquidate(client, scenario_id).status_code == 200
    after = fund(client, scenario_id, period_no="P-AFTER").get_json()
    # 开场截点看的是固化仓位，减仓不改变它。
    assert [(e["account_no"], e["qty"], e["amount"]) for e in before["entries"]] == [
        (e["account_no"], e["qty"], e["amount"]) for e in after["entries"]
    ]


def test_receipt_cutoff_uses_position_after_receipt(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    # 第一单：多头穿仓 500，减空头 1001/1002 各 300/200，之后 1001=100、1002=100。
    receipt = liquidate(client, scenario_id).get_json()
    assert receipt["receipt_no"] == 1

    # 第二单：再减 200，改变账面（可减仅剩 300 手）。
    second = liquidate(
        client, scenario_id, order_no="LQ-2", lots=200, mark_price=10400
    ).get_json()
    assert second["status"] == "filled"

    # 以第一张回执为截点：只按该时点仓位计费。
    at_first = fund(
        client,
        scenario_id,
        period_no="P-R1",
        cutoff_type="receipt",
        cutoff_receipt_no=1,
    )
    assert at_first.status_code == 201, at_first.get_json()
    positions = {
        e["account_no"]: e["qty"]
        for e in at_first.get_json()["entries"]
        if e["kind"] == "account"
    }
    assert positions[1001] == 100
    assert positions[1002] == 100
    assert positions[1003] == 500  # 第一单未动 1003
    assert positions[1005] == 600

    # 以第二张回执为截点，仓位更小，费额不同。
    at_second = fund(
        client,
        scenario_id,
        period_no="P-R2",
        cutoff_type="receipt",
        cutoff_receipt_no=2,
    ).get_json()
    assert at_second["net_amount"] != at_first.get_json()["net_amount"]


def test_funding_interleaved_with_liquidations_does_not_change_book(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    liquidate(client, scenario_id, order_no="LQ-1")
    fund(client, scenario_id, period_no="P-1")
    liquidate(client, scenario_id, order_no="LQ-2", lots=50)
    fund(client, scenario_id, period_no="P-2")
    liquidate(client, scenario_id, order_no="LQ-3", lots=20)

    current = client.get(f"/api/scenarios/{scenario_id}").get_json()
    # 资金费不触碰仓位、挂单与穿仓回执。
    assert [p["period_no"] for p in current["funding_periods"]] == ["P-1", "P-2"]
    assert [r["order_no"] for r in current["receipts"]] == ["LQ-1", "LQ-2", "LQ-3"]
    # 仓位与只跑穿仓单时一致：逐步重算。
    recomputed = create(client)["scenario"]["id"]
    liquidate(client, recomputed, order_no="LQ-1")
    liquidate(client, recomputed, order_no="LQ-2", lots=50)
    liquidate(client, recomputed, order_no="LQ-3", lots=20)
    plain = client.get(f"/api/scenarios/{recomputed}").get_json()
    assert current["accounts"] == plain["accounts"]
    assert current["orders"] == plain["orders"]


def test_funding_replay_identical_returns_first_entries(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    body = {
        "period_no": "P-REPLAY",
        "settle_price": 10000,
        "rate_bps": -7,
        "cutoff_type": "opening",
    }
    first = fund(client, scenario_id, **body)
    assert first.status_code == 201
    assert not first.headers.get("X-Idempotent-Replay")
    first_body = first.get_json()

    # 期间穿插减仓，原样重送仍返回首份分录，且不再新增。
    liquidate(client, scenario_id, order_no="LQ-MID")
    replay = fund(client, scenario_id, **body)
    assert replay.status_code == 201
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.get_json() == first_body

    listed = client.get(f"/api/scenarios/{scenario_id}/funding").get_json()["periods"]
    assert len(listed) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"settle_price": 10001},
        {"rate_bps": 11},
        {"cutoff_type": "receipt", "cutoff_receipt_no": 1},
        {"period_no": "P-OTHER"},
    ],
)
def test_funding_changed_params_rejected(client, change):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    liquidate(client, scenario_id)  # 供回执截点使用
    fund(client, scenario_id, period_no="P-1")

    response = fund(client, scenario_id, **change)
    if change.get("period_no") == "P-OTHER":
        # 换了期号即为新一期，允许办理。
        assert response.status_code == 201
        return
    assert response.status_code == 409
    assert response.get_json()["error"] == "period_no_conflict"

    listed = client.get(f"/api/scenarios/{scenario_id}/funding").get_json()["periods"]
    # 账簿照旧：仍只有首期，且仓位未被资金费影响。
    assert len(listed) == 1
    assert listed[0]["period_no"] == "P-1"


def test_funding_period_scoped_per_scenario(client):
    first = create(client)
    second = create(client)
    a = fund(client, first["scenario"]["id"], period_no="P-1")
    b = fund(client, second["scenario"]["id"], period_no="P-1")
    assert a.status_code == b.status_code == 201
    assert a.get_json()["scenario_id"] != b.get_json()["scenario_id"]
    assert a.get_json()["period_id"] == b.get_json()["period_id"] == 1


def test_funding_cutoff_receipt_must_exist(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    response = fund(
        client, scenario_id, cutoff_type="receipt", cutoff_receipt_no=99
    )
    assert response.status_code == 400
    assert response.get_json()["field"] == "cutoff_receipt_no"
    assert client.get(f"/api/scenarios/{scenario_id}/funding").get_json()["periods"] == []


def test_funding_validation_errors(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    for field, body in [
        ("period_no", dict(period_no="")),
        ("settle_price", dict(settle_price=-1)),
        ("rate_bps", dict(rate_bps="1.5")),
        ("cutoff_type", dict(cutoff_type="x")),
        ("cutoff_receipt_no", dict(cutoff_type="receipt")),
    ]:
        response = fund(client, scenario_id, **body)
        assert response.status_code == 400, (field, response.get_json())
        assert response.get_json()["field"] == field
    assert client.get(f"/api/scenarios/{scenario_id}/funding").get_json()["periods"] == []


def test_funding_unknown_scenario_and_period_404(client):
    assert fund(client, 99999, period_no="P-1").status_code == 404
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    assert client.get(f"/api/scenarios/{scenario_id}/funding/42").status_code == 404


def test_funding_negative_rate_reverses_direction(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    period = fund(client, scenario_id, rate_bps=-10, settle_price=10000).get_json()
    by_no = {e["account_no"]: e for e in period["entries"] if e["kind"] == "account"}
    # 负费率：多头收、空头付。
    assert by_no[1005]["amount"] == 6000
    assert by_no[1001]["amount"] == -4000
    assert period["clearing_amount"] == period["net_amount"] * -1


def test_funding_survives_restart(tmp_path):
    database = str(tmp_path / "restart-funding.sqlite3")
    application = app_module.create_app({"TESTING": True, "DATABASE": database})
    with application.test_client() as test_client:
        snapshot = create(test_client)
        scenario_id = snapshot["scenario"]["id"]
        liquidate(test_client, scenario_id)
        period = fund(
            test_client,
            scenario_id,
            cutoff_type="receipt",
            cutoff_receipt_no=1,
        ).get_json()

    restarted = app_module.create_app({"TESTING": True, "DATABASE": database})
    with restarted.test_client() as test_client:
        listed = test_client.get(f"/api/scenarios/{scenario_id}/funding").get_json()["periods"]
        assert listed == [period]
        replay = fund(
            test_client,
            scenario_id,
            cutoff_type="receipt",
            cutoff_receipt_no=1,
        )
        assert replay.headers.get("X-Idempotent-Replay") == "true"
        assert replay.get_json() == period


def test_old_database_gains_opening_qty_column(tmp_path):
    """旧库（无 opening_qty）启动时自动补列，初值取当前仓位。"""
    database = str(tmp_path / "legacy.sqlite3")
    conn = db.connect(database)
    try:
        conn.executescript(
            """
            CREATE TABLE scenarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE accounts (
                scenario_id INTEGER NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
                account_no INTEGER NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('long', 'short')),
                qty INTEGER NOT NULL CHECK (qty >= 0),
                open_price INTEGER NOT NULL CHECK (open_price >= 0),
                PRIMARY KEY (scenario_id, account_no)
            );
            INSERT INTO scenarios (symbol, created_at) VALUES ('LEGACY', '2026-01-01T00:00:00+00:00');
            INSERT INTO accounts (scenario_id, account_no, side, qty, open_price)
                VALUES (1, 7, 'short', 123, 5000);
            """
        )
    finally:
        conn.close()

    db.init_db(database)
    conn = db.connect(database)
    try:
        row = conn.execute(
            "SELECT qty, opening_qty FROM accounts WHERE account_no = 7"
        ).fetchone()
        assert row["qty"] == row["opening_qty"] == 123
    finally:
        conn.close()


def test_legacy_receipt_without_snapshot_reconstructs_cutoff(client, tmp_path):
    """旧库回执无仓位快照时，用“当前仓位 + 其后减仓量”还原截点。"""
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    first = liquidate(client, scenario_id).get_json()
    liquidate(client, scenario_id, order_no="LQ-2", lots=200, mark_price=10400)

    database = client.application.config["DATABASE"]
    conn = db.connect(database)
    try:
        conn.execute(
            "DELETE FROM receipt_positions WHERE scenario_id = ? AND receipt_no = ?",
            (scenario_id, first["receipt_no"]),
        )
    finally:
        conn.close()

    period = fund(
        client,
        scenario_id,
        cutoff_type="receipt",
        cutoff_receipt_no=first["receipt_no"],
    )
    assert period.status_code == 201, period.get_json()
    positions = {
        e["account_no"]: e["qty"]
        for e in period.get_json()["entries"]
        if e["kind"] == "account"
    }
    # 与有快照时一致：1001=100、1002=100、1003=500。
    assert positions[1001] == 100
    assert positions[1002] == 100
    assert positions[1003] == 500


def test_shortage_receipt_can_be_used_as_cutoff(client):
    snapshot = create(client)
    scenario_id = snapshot["scenario"]["id"]
    shortage = liquidate(client, scenario_id, lots=9999).get_json()
    assert shortage["status"] == "shortage"
    period = fund(
        client,
        scenario_id,
        cutoff_type="receipt",
        cutoff_receipt_no=shortage["receipt_no"],
    )
    assert period.status_code == 201
    # 缺口回执账面未动，截点仓位等于开场仓位。
    opening = fund(client, scenario_id, period_no="P-OPEN").get_json()
    trim = lambda p: [(e["account_no"], e["qty"]) for e in p["entries"]]
    assert trim(period.get_json()) == trim(opening)
