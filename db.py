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
"""


class ScenarioNotFound(LookupError):
    pass


class OrderNoConflict(RuntimeError):
    def __init__(self, order_no: str):
        super().__init__(f"单号 {order_no} 已办理，内容与首份回执不一致")
        self.order_no = order_no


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
    finally:
        conn.close()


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
    }


def list_scenarios(conn: sqlite3.Connection, limit: int = 50) -> list:
    rows = conn.execute(
        """
        SELECT s.id, s.symbol, s.created_at,
               (SELECT COUNT(*) FROM accounts a WHERE a.scenario_id = s.id) AS account_count,
               (SELECT COUNT(*) FROM receipts r WHERE r.scenario_id = s.id) AS receipt_count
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
            "INSERT INTO accounts (scenario_id, account_no, side, qty, open_price) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    scenario_id,
                    account["account_no"],
                    account["side"],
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
        conn.execute("COMMIT")
        return receipt, False
    except Exception:
        conn.execute("ROLLBACK")
        raise
