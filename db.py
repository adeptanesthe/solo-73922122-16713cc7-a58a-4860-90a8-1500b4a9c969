"""SQLite 账面与回执存储。

状态变更（账户仓位、只减仓挂单、回执）在同一事务内完成。幂等键为
（演练, 单号）：同号同内容返回首份回执，同号不同内容拒绝。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

import engine

SCHEMA = """
CREATE TABLE IF NOT EXISTS scenarios (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    scenario_id INTEGER NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
    account_no  INTEGER NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('long', 'short')),
    qty         INTEGER NOT NULL CHECK (qty >= 0),
    -- 开场仓位在创建演练时固化，穿仓减仓只改 qty，不动 opening_qty，
    -- 供资金费“开场截点”在既有演练上补记时使用。
    opening_qty INTEGER NOT NULL CHECK (opening_qty >= 0),
    open_price  INTEGER NOT NULL CHECK (open_price >= 0),
    PRIMARY KEY (scenario_id, account_no)
);

CREATE TABLE IF NOT EXISTS orders (
    scenario_id INTEGER NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    account_no  INTEGER NOT NULL,
    side        TEXT NOT NULL CHECK (side IN ('long', 'short')),
    qty         INTEGER NOT NULL CHECK (qty > 0),
    PRIMARY KEY (scenario_id, seq),
    FOREIGN KEY (scenario_id, account_no)
        REFERENCES accounts(scenario_id, account_no) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS receipts (
    scenario_id  INTEGER NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
    order_no     TEXT NOT NULL,
    receipt_no   INTEGER NOT NULL,
    request_hash TEXT NOT NULL,
    request_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    status_code  INTEGER NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (scenario_id, order_no),
    UNIQUE (scenario_id, receipt_no)
);

-- 每张回执办理后的逐户仓位快照，用于把既有回执作为资金费截点。
CREATE TABLE IF NOT EXISTS receipt_positions (
    scenario_id INTEGER NOT NULL,
    receipt_no  INTEGER NOT NULL,
    account_no  INTEGER NOT NULL,
    qty         INTEGER NOT NULL CHECK (qty >= 0),
    PRIMARY KEY (scenario_id, receipt_no, account_no),
    FOREIGN KEY (scenario_id, receipt_no)
        REFERENCES receipts(scenario_id, receipt_no) ON DELETE CASCADE
);

-- 资金费期：截点种类与截点回执在办理时固化，之后账面变化不影响本期。
CREATE TABLE IF NOT EXISTS funding_periods (
    scenario_id        INTEGER NOT NULL REFERENCES scenarios(id) ON DELETE CASCADE,
    period_id          INTEGER NOT NULL,
    period_no          TEXT NOT NULL,
    settle_price       INTEGER NOT NULL CHECK (settle_price >= 0),
    rate_bps           INTEGER NOT NULL,
    cutoff_type        TEXT NOT NULL CHECK (cutoff_type IN ('opening', 'receipt')),
    cutoff_receipt_no  INTEGER,
    account_count      INTEGER NOT NULL,
    total_fee          INTEGER NOT NULL,
    net_amount         INTEGER NOT NULL,
    clearing_amount    INTEGER NOT NULL,
    request_hash       TEXT NOT NULL,
    request_json       TEXT NOT NULL,
    response_json      TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    PRIMARY KEY (scenario_id, period_id),
    UNIQUE (scenario_id, period_no)
);

CREATE TABLE IF NOT EXISTS funding_entries (
    scenario_id  INTEGER NOT NULL,
    period_id    INTEGER NOT NULL,
    line_no      INTEGER NOT NULL,
    account_no   INTEGER,
    kind         TEXT NOT NULL CHECK (kind IN ('account', 'clearing')),
    side         TEXT,
    qty          INTEGER,
    fee          INTEGER NOT NULL,
    amount       INTEGER NOT NULL,
    PRIMARY KEY (scenario_id, period_id, line_no),
    FOREIGN KEY (scenario_id, period_id)
        REFERENCES funding_periods(scenario_id, period_id) ON DELETE CASCADE
);
"""


class ScenarioNotFound(LookupError):
    pass


class OrderNoConflict(RuntimeError):
    def __init__(self, order_no: str):
        super().__init__(f"单号 {order_no} 已办理，内容与首份回执不一致")
        self.order_no = order_no


class FundingPeriodConflict(RuntimeError):
    def __init__(self, period_no: str):
        super().__init__(f"期号 {period_no} 已补记，参数与首份分录不一致")
        self.period_no = period_no


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(path: str) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
        _migrate(conn)
    finally:
        conn.close()


def _migrate(conn: sqlite3.Connection) -> None:
    """给旧库补列：开场仓位列初值取当时的当前仓位。"""
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(accounts)")}
    if "opening_qty" in columns:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN opening_qty INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("UPDATE accounts SET opening_qty = qty")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _request_hash(payload: dict) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _scenario_row(conn: sqlite3.Connection, scenario_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, symbol, created_at FROM scenarios WHERE id = ?", (scenario_id,)
    ).fetchone()
    if row is None:
        raise ScenarioNotFound(scenario_id)
    return row


def scenario_snapshot(conn: sqlite3.Connection, scenario_id: int) -> dict:
    row = _scenario_row(conn, scenario_id)
    accounts = [
        dict(item)
        for item in conn.execute(
            "SELECT account_no, side, qty, open_price FROM accounts "
            "WHERE scenario_id = ? ORDER BY account_no",
            (scenario_id,),
        )
    ]
    orders = [
        dict(item)
        for item in conn.execute(
            "SELECT seq, account_no, side, qty FROM orders "
            "WHERE scenario_id = ? ORDER BY seq",
            (scenario_id,),
        )
    ]
    receipts = []
    for item in conn.execute(
        "SELECT receipt_no, response_json FROM receipts "
        "WHERE scenario_id = ? ORDER BY receipt_no",
        (scenario_id,),
    ):
        receipt = json.loads(item["response_json"])
        receipts.append(receipt)
    return {
        "scenario": {
            "id": row["id"],
            "symbol": row["symbol"],
            "created_at": row["created_at"],
        },
        "accounts": accounts,
        "orders": orders,
        "receipts": receipts,
        "funding_periods": list_funding_periods(conn, scenario_id),
    }


def list_scenarios(conn: sqlite3.Connection, limit: int = 50) -> list:
    rows = conn.execute(
        """
        SELECT s.id, s.symbol, s.created_at,
               (SELECT COUNT(*) FROM accounts a WHERE a.scenario_id = s.id) AS account_count,
               (SELECT COUNT(*) FROM receipts r WHERE r.scenario_id = s.id) AS receipt_count,
               (SELECT COUNT(*) FROM funding_periods f WHERE f.scenario_id = s.id) AS funding_count
        FROM scenarios s
        ORDER BY s.id DESC
        LIMIT ?
        """,
        (limit,),
    )
    return [dict(row) for row in rows]


def create_scenario(
    conn: sqlite3.Connection, symbol, accounts_payload, orders_payload
) -> dict:
    symbol = engine.normalize_symbol(symbol)
    if not isinstance(accounts_payload, list) or not accounts_payload:
        raise engine.ValidationError("accounts", "至少录入一个账户")
    if not isinstance(orders_payload, list):
        raise engine.ValidationError("orders", "挂单必须为数组")

    accounts = [engine.normalize_account(item) for item in accounts_payload]
    seen = set()
    for account in accounts:
        if account["account_no"] in seen:
            raise engine.ValidationError(
                "account_no", f"账户编号 {account['account_no']} 重复"
            )
        seen.add(account["account_no"])
    by_no = {account["account_no"]: account for account in accounts}

    orders = []
    order_total: dict = {}
    for seq, item in enumerate(orders_payload, start=1):
        order = engine.normalize_order(item)
        account = by_no.get(order["account_no"])
        if account is None:
            raise engine.ValidationError(
                "account_no", f"挂单引用了不存在的账户 {order['account_no']}"
            )
        order["seq"] = seq
        order["side"] = account["side"]
        orders.append(order)
        order_total[order["account_no"]] = (
            order_total.get(order["account_no"], 0) + order["qty"]
        )

    for account_no, total in order_total.items():
        position = by_no[account_no]["qty"]
        if total > position:
            raise engine.ValidationError(
                "orders",
                f"账户 {account_no} 的只减仓挂单合计 {total} 超过持仓 {position}",
            )

    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(
            "INSERT INTO scenarios (symbol, created_at) VALUES (?, ?)",
            (symbol, utc_now()),
        )
        scenario_id = cursor.lastrowid
        conn.executemany(
            "INSERT INTO accounts (scenario_id, account_no, side, qty, opening_qty, open_price) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    scenario_id,
                    account["account_no"],
                    account["side"],
                    account["qty"],
                    account["qty"],
                    account["open_price"],
                )
                for account in accounts
            ],
        )
        conn.executemany(
            "INSERT INTO orders (scenario_id, seq, account_no, side, qty) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (scenario_id, order["seq"], order["account_no"], order["side"], order["qty"])
                for order in orders
            ],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return scenario_snapshot(conn, scenario_id)


def _build_receipt(
    scenario_id: int,
    receipt_no: int,
    request: engine.LiquidationRequest,
    plan: dict,
    created_at: str,
) -> dict:
    return {
        "scenario_id": scenario_id,
        "receipt_no": receipt_no,
        "order_no": request.order_no,
        "status": plan["status"],
        "direction": request.direction,
        "lots": request.lots,
        "mark_price": request.mark_price,
        "bankruptcy_price": request.bankruptcy_price,
        "filled": plan["filled"],
        "available": plan["available"],
        "opposite_total": plan["opposite_total"],
        "gap": plan["gap"],
        "total_pnl": plan["total_pnl"],
        "reductions": plan["reductions"],
        "order_changes": plan["order_changes"],
        "created_at": created_at,
    }


def process_liquidation(
    conn: sqlite3.Connection, scenario_id: int, payload: dict
) -> tuple[dict, bool]:
    """办理穿仓单，返回（回执, 是否为幂等重放）。"""
    request = engine.normalize_liquidation(payload)
    request_payload = request.as_payload()
    request_hash = _request_hash(request_payload)

    conn.execute("BEGIN IMMEDIATE")
    try:
        _scenario_row(conn, scenario_id)

        existing = conn.execute(
            "SELECT request_hash, response_json, status_code FROM receipts "
            "WHERE scenario_id = ? AND order_no = ?",
            (scenario_id, request.order_no),
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise OrderNoConflict(request.order_no)
            conn.execute("COMMIT")
            return json.loads(existing["response_json"]), True

        accounts = [
            engine.Account(
                account_no=row["account_no"],
                side=row["side"],
                qty=row["qty"],
                open_price=row["open_price"],
            )
            for row in conn.execute(
                "SELECT account_no, side, qty, open_price FROM accounts "
                "WHERE scenario_id = ? ORDER BY account_no",
                (scenario_id,),
            )
        ]
        orders = [
            engine.ReduceOrder(
                seq=row["seq"],
                account_no=row["account_no"],
                side=row["side"],
                qty=row["qty"],
            )
            for row in conn.execute(
                "SELECT seq, account_no, side, qty FROM orders "
                "WHERE scenario_id = ? ORDER BY seq",
                (scenario_id,),
            )
        ]

        plan = engine.plan_liquidation(accounts, orders, request)

        next_no = conn.execute(
            "SELECT COALESCE(MAX(receipt_no), 0) + 1 FROM receipts WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchone()[0]
        receipt = _build_receipt(
            scenario_id, next_no, request, plan, utc_now()
        )

        if plan["status"] == engine.FILLED:
            for reduction in plan["reductions"]:
                cursor = conn.execute(
                    "UPDATE accounts SET qty = ? "
                    "WHERE scenario_id = ? AND account_no = ?",
                    (
                        reduction["qty_after"],
                        scenario_id,
                        reduction["account_no"],
                    ),
                )
                if cursor.rowcount != 1:  # pragma: no cover - 防御性校验
                    raise AssertionError("account update lost row")
            for change in plan["order_changes"]:
                if change["action"] == "cancelled":
                    cursor = conn.execute(
                        "DELETE FROM orders WHERE scenario_id = ? AND seq = ?",
                        (scenario_id, change["seq"]),
                    )
                else:
                    cursor = conn.execute(
                        "UPDATE orders SET qty = ? WHERE scenario_id = ? AND seq = ?",
                        (change["qty_after"], scenario_id, change["seq"]),
                    )
                if cursor.rowcount != 1:  # pragma: no cover - 防御性校验
                    raise AssertionError("order update lost row")

        conn.execute(
            "INSERT INTO receipts (scenario_id, order_no, receipt_no, request_hash, "
            "request_json, response_json, status_code, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scenario_id,
                request.order_no,
                next_no,
                request_hash,
                _canonical(request_payload),
                _canonical(receipt),
                200,
                receipt["created_at"],
            ),
        )
        # 无论足额还是缺口，都记下办理后的仓位快照：缺口时账面未动，
        # 快照即当前仓位，回执仍可作资金费截点。
        conn.executemany(
            "INSERT INTO receipt_positions (scenario_id, receipt_no, account_no, qty) "
            "VALUES (?, ?, ?, ?)",
            [
                (scenario_id, next_no, row["account_no"], row["qty"])
                for row in conn.execute(
                    "SELECT account_no, qty FROM accounts WHERE scenario_id = ?",
                    (scenario_id,),
                )
            ],
        )
        conn.execute("COMMIT")
        return receipt, False
    except Exception:
        conn.execute("ROLLBACK")
        raise


# ---------- 资金费补记 ----------


def _funding_body(row: sqlite3.Row, entries: list) -> dict:
    return {
        "scenario_id": row["scenario_id"],
        "period_id": row["period_id"],
        "period_no": row["period_no"],
        "settle_price": row["settle_price"],
        "rate_bps": row["rate_bps"],
        "cutoff_type": row["cutoff_type"],
        "cutoff_receipt_no": row["cutoff_receipt_no"],
        "account_count": row["account_count"],
        "total_fee": row["total_fee"],
        "net_amount": row["net_amount"],
        "clearing_amount": row["clearing_amount"],
        "created_at": row["created_at"],
        "entries": entries,
    }


def _funding_entries(conn: sqlite3.Connection, scenario_id: int, period_id: int) -> list:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT line_no, kind, account_no, side, qty, fee, amount "
            "FROM funding_entries WHERE scenario_id = ? AND period_id = ? "
            "ORDER BY line_no",
            (scenario_id, period_id),
        )
    ]


def list_funding_periods(conn: sqlite3.Connection, scenario_id: int) -> list:
    """演练内所有资金费期（含逐户分录），按办理顺序排列。"""
    periods = []
    for row in conn.execute(
        "SELECT * FROM funding_periods WHERE scenario_id = ? ORDER BY period_id",
        (scenario_id,),
    ):
        periods.append(_funding_body(row, _funding_entries(conn, scenario_id, row["period_id"])))
    return periods


def get_funding_period(
    conn: sqlite3.Connection, scenario_id: int, period_id: int
) -> dict:
    row = conn.execute(
        "SELECT * FROM funding_periods WHERE scenario_id = ? AND period_id = ?",
        (scenario_id, period_id),
    ).fetchone()
    if row is None:
        raise FundingPeriodNotFound(scenario_id, period_id)
    return _funding_body(row, _funding_entries(conn, scenario_id, row["period_id"]))


class FundingPeriodNotFound(LookupError):
    def __init__(self, scenario_id: int, period_id: int):
        super().__init__(f"演练 {scenario_id} 不存在资金费期 {period_id}")
        self.scenario_id = scenario_id
        self.period_id = period_id


def _reconstruct_positions_after_receipt(
    conn: sqlite3.Connection, scenario_id: int, receipt_no: int
) -> list:
    """老回执没有仓位快照时的兜底：由当前仓位加回其后各单的减仓量。

    账面只由穿仓回执推动，因此“截点仓位 = 当前仓位 + 截点之后各单减仓量”
    精确成立；缺口回执不改账面，无需处理。
    """
    current = {
        row["account_no"]: (row["side"], row["qty"])
        for row in conn.execute(
            "SELECT account_no, side, qty FROM accounts WHERE scenario_id = ?",
            (scenario_id,),
        )
    }
    later = conn.execute(
        "SELECT response_json FROM receipts "
        "WHERE scenario_id = ? AND receipt_no > ? ORDER BY receipt_no",
        (scenario_id, receipt_no),
    )
    for row in later:
        receipt = json.loads(row["response_json"])
        for reduction in receipt.get("reductions", []):
            account_no = reduction["account_no"]
            if account_no in current:
                side, qty = current[account_no]
                current[account_no] = (side, qty + reduction["reduced"])
    return [
        (account_no, side, qty)
        for account_no, (side, qty) in sorted(current.items())
    ]


def _cutoff_positions(
    conn: sqlite3.Connection, scenario_id: int, request: engine.FundingRequest
) -> list:
    """按截点取逐户仓位，返回 [(account_no, side, qty)]。

    回执截点只读取该回执办理后的快照；截点之后的穿仓减仓不计入本期。
    """
    if request.cutoff_type == engine.CUTOFF_OPENING:
        # 开场仓位固化在 opening_qty，既有演练补记时也不受之后减仓影响。
        rows = conn.execute(
            "SELECT account_no, side, opening_qty FROM accounts "
            "WHERE scenario_id = ? ORDER BY account_no",
            (scenario_id,),
        )
        return [(row[0], row[1], row[2]) for row in rows]

    receipt = conn.execute(
        "SELECT receipt_no FROM receipts WHERE scenario_id = ? AND receipt_no = ?",
        (scenario_id, request.cutoff_receipt_no),
    ).fetchone()
    if receipt is None:
        raise engine.ValidationError(
            "cutoff_receipt_no", f"演练内不存在回执 #{request.cutoff_receipt_no}"
        )
    rows = conn.execute(
        "SELECT p.account_no, a.side, p.qty "
        "FROM receipt_positions p "
        "JOIN accounts a ON a.scenario_id = p.scenario_id "
        "AND a.account_no = p.account_no "
        "WHERE p.scenario_id = ? AND p.receipt_no = ? "
        "ORDER BY p.account_no",
        (scenario_id, request.cutoff_receipt_no),
    ).fetchall()
    if rows:
        return [(row[0], row[1], row[2]) for row in rows]
    return _reconstruct_positions_after_receipt(
        conn, scenario_id, request.cutoff_receipt_no
    )


def create_funding_period(
    conn: sqlite3.Connection, scenario_id: int, payload: dict
) -> tuple[dict, bool]:
    """补记一期资金费，返回（期分录, 是否为幂等重放）。"""
    request = engine.normalize_funding(payload)
    request_payload = request.as_payload()
    request_hash = _request_hash(request_payload)

    conn.execute("BEGIN IMMEDIATE")
    try:
        _scenario_row(conn, scenario_id)

        existing = conn.execute(
            "SELECT request_hash, response_json FROM funding_periods "
            "WHERE scenario_id = ? AND period_no = ?",
            (scenario_id, request.period_no),
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != request_hash:
                raise FundingPeriodConflict(request.period_no)
            conn.execute("COMMIT")
            return json.loads(existing["response_json"]), True

        positions = _cutoff_positions(conn, scenario_id, request)
        plan = engine.plan_funding(positions, request.settle_price, request.rate_bps)
        if plan["account_count"] == 0:
            raise engine.ValidationError(
                "cutoff_type", "截点无正仓位，本期无分录可记"
            )

        period_id = conn.execute(
            "SELECT COALESCE(MAX(period_id), 0) + 1 FROM funding_periods WHERE scenario_id = ?",
            (scenario_id,),
        ).fetchone()[0]
        created_at = utc_now()
        body = {
            "scenario_id": scenario_id,
            "period_id": period_id,
            "period_no": request.period_no,
            "settle_price": request.settle_price,
            "rate_bps": request.rate_bps,
            "cutoff_type": request.cutoff_type,
            "cutoff_receipt_no": request.cutoff_receipt_no,
            "account_count": plan["account_count"],
            "total_fee": plan["total_fee"],
            "net_amount": plan["net_amount"],
            "clearing_amount": plan["clearing_amount"],
            "created_at": created_at,
            "entries": [],
        }
        conn.execute(
            "INSERT INTO funding_periods (scenario_id, period_id, period_no, "
            "settle_price, rate_bps, cutoff_type, cutoff_receipt_no, account_count, "
            "total_fee, net_amount, clearing_amount, request_hash, request_json, "
            "response_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scenario_id,
                period_id,
                request.period_no,
                request.settle_price,
                request.rate_bps,
                request.cutoff_type,
                request.cutoff_receipt_no,
                plan["account_count"],
                plan["total_fee"],
                plan["net_amount"],
                plan["clearing_amount"],
                request_hash,
                _canonical(request_payload),
                _canonical(body),
                created_at,
            ),
        )

        line_no = 0
        for entry in plan["entries"]:
            line_no += 1
            conn.execute(
                "INSERT INTO funding_entries (scenario_id, period_id, line_no, "
                "account_no, kind, side, qty, fee, amount) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    scenario_id,
                    period_id,
                    line_no,
                    entry["account_no"],
                    engine.ENTRY_ACCOUNT,
                    entry["side"],
                    entry["qty"],
                    entry["fee"],
                    entry["amount"],
                ),
            )
            body["entries"].append(dict(entry, line_no=line_no, kind=engine.ENTRY_ACCOUNT))
        line_no += 1
        conn.execute(
            "INSERT INTO funding_entries (scenario_id, period_id, line_no, "
            "account_no, kind, side, qty, fee, amount) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                scenario_id,
                period_id,
                line_no,
                None,
                engine.ENTRY_CLEARING,
                None,
                None,
                plan["clearing_amount"],
                plan["clearing_amount"],
            ),
        )
        body["entries"].append(
            {
                "line_no": line_no,
                "kind": engine.ENTRY_CLEARING,
                "account_no": None,
                "side": None,
                "qty": None,
                "fee": plan["clearing_amount"],
                "amount": plan["clearing_amount"],
            }
        )

        conn.execute(
            "UPDATE funding_periods SET response_json = ? "
            "WHERE scenario_id = ? AND period_id = ?",
            (_canonical(body), scenario_id, period_id),
        )
        conn.execute("COMMIT")
        return body, False
    except Exception:
        conn.execute("ROLLBACK")
        raise
