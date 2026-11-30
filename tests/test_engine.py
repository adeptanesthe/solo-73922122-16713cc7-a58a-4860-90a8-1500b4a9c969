import random
import time

import engine
from engine import (
    Account,
    LiquidationRequest,
    ReduceOrder,
    allocate_reductions,
    plan_liquidation,
    settle_pnl,
)


def brute_allocate(accounts, lots, mark_price, bankrupt_direction):
    """逐手贪心的参照实现，仅用于测试。"""
    opposite = engine.OPPOSITE[bankrupt_direction]
    state = {}
    for account in accounts:
        if account.side != opposite or account.qty <= 0:
            continue
        profit = engine.per_lot_profit(account.side, account.open_price, mark_price)
        if profit > 0:
            state[account.account_no] = [account.qty, profit]
    if sum(qty for qty, _ in state.values()) < lots:
        return None
    result = {}
    for _ in range(lots):
        best = None
        best_no = None
        for account_no, (qty, profit) in state.items():
            if qty <= 0:
                continue
            value = qty * profit
            if value <= 0:
                continue
            if best is None or value > best or (value == best and account_no < best_no):
                best = value
                best_no = account_no
        assert best_no is not None
        result[best_no] = result.get(best_no, 0) + 1
        state[best_no][0] -= 1
    return result


def random_accounts(rng, count, id_pool=range(1, 40)):
    numbers = rng.sample(list(id_pool), count)
    return [
        Account(
            account_no=number,
            side=rng.choice(engine.SIDES),
            qty=rng.randint(0, 8),
            open_price=rng.randint(80, 120),
        )
        for number in numbers
    ]


def eligible_total(accounts, mark_price, direction):
    opposite = engine.OPPOSITE[direction]
    total = 0
    for account in accounts:
        if account.side == opposite:
            profit = engine.per_lot_profit(account.side, account.open_price, mark_price)
            if profit > 0:
                total += account.qty
    return total


# ---------- 单手盈亏与结算 ----------


def test_per_lot_profit_signs():
    assert engine.per_lot_profit("short", 100, 90) == 10
    assert engine.per_lot_profit("long", 90, 100) == 10
    assert engine.per_lot_profit("short", 90, 100) == -10
    assert engine.per_lot_profit("long", 100, 90) == -10


def test_settle_pnl_uses_bankruptcy_price():
    # 空头开仓 10500，破产价 9600：价格下跌，空头盈利。
    assert settle_pnl("short", 10500, 9600, 400) == 360_000
    # 多头开仓 9800，破产价 9600：价格下跌，多头亏损。
    assert settle_pnl("long", 9800, 9600, 150) == -30_000
    # 空头开仓 9000，破产价 9600：价格上涨，空头亏损。
    assert settle_pnl("short", 9000, 9600, 100) == -60_000


# ---------- 减仓分配 ----------


def test_allocation_matches_brute_force_random():
    rng = random.Random(20261129)
    for _ in range(6000):
        accounts = random_accounts(rng, rng.randint(1, 7))
        mark_price = rng.randint(90, 110)
        direction = rng.choice(engine.SIDES)
        available = eligible_total(accounts, mark_price, direction)
        lots = rng.randint(1, max(1, available + 3))
        allocation = allocate_reductions(accounts, lots, mark_price, direction)
        expected = brute_allocate(accounts, lots, mark_price, direction)
        if expected is None:
            assert allocation.status == engine.SHORTAGE
            assert allocation.gap == lots - available
            assert allocation.available == available
        else:
            assert allocation.status == engine.FILLED
            assert allocation.allocations == expected
            assert sum(allocation.allocations.values()) == lots


def test_allocation_tie_prefers_smaller_account_no():
    accounts = [
        Account(1002, "short", 10, 110),
        Account(1001, "short", 10, 110),
        Account(1003, "short", 10, 110),
    ]
    # 三户完全相同，每户价值序列 100/90/.../10。
    # 取 4 手：三户第 1 手（100/100/100）后，第 4 手是并列的 90，按编号归 1001。
    allocation = allocate_reductions(accounts, 4, 100, "long")
    assert allocation.allocations == {1001: 2, 1002: 1, 1003: 1}
    # 取 12 手，每户恰好 4 手。
    allocation = allocate_reductions(accounts, 12, 100, "long")
    assert allocation.allocations == {1001: 4, 1002: 4, 1003: 4}


def test_allocation_tie_within_threshold_uses_account_order():
    # 两户每手浮盈 5、各 4 手，价值序列都是 20/15/10/5。
    # 取 5 手：20、15 各取两户，第 5 手是并列的 10，按编号归 1001。
    accounts = [
        Account(1001, "short", 4, 105),
        Account(1002, "short", 4, 105),
    ]
    allocation = allocate_reductions(accounts, 5, 100, "long")
    assert allocation.allocations == {1001: 3, 1002: 2}


def test_allocation_concentrates_on_highest_remaining_profit():
    accounts = [
        Account(1, "short", 10, 150),  # 每手 50，价值 500..50
        Account(2, "short", 2, 110),   # 每手 10，价值 20/10
    ]
    allocation = allocate_reductions(accounts, 3, 100, "long")
    assert allocation.allocations == {1: 3}
    assert allocation.threshold == 400


def test_allocation_skips_zero_and_negative_profit():
    accounts = [
        Account(1, "short", 10, 100),  # 浮盈 0，不可减
        Account(2, "short", 10, 90),   # 浮亏，不可减
        Account(3, "long", 10, 80),    # 同向，不参与
        Account(4, "short", 5, 120),   # 唯一可选
    ]
    allocation = allocate_reductions(accounts, 5, 100, "long")
    assert allocation.allocations == {4: 5}
    shortage = allocate_reductions(accounts, 6, 100, "long")
    assert shortage.status == engine.SHORTAGE
    assert shortage.available == 5
    assert shortage.opposite_total == 25
    assert shortage.gap == 1


def test_allocation_million_lots_is_fast():
    accounts = [
        Account(number, "short", 1_000_000, 1000 + number) for number in range(1, 101)
    ]
    start = time.time()
    allocation = allocate_reductions(accounts, 50_000_000, 1000, "long")
    elapsed = time.time() - start
    assert allocation.status == engine.FILLED
    assert sum(allocation.allocations.values()) == 50_000_000
    assert elapsed < 0.5


# ---------- 完整方案与挂单收缩 ----------


def make_plan_accounts():
    return [
        Account(1001, "short", 400, 10500),
        Account(1002, "short", 300, 10500),
        Account(1003, "short", 500, 10100),
        Account(1004, "short", 200, 9900),
        Account(1005, "long", 600, 9800),
        Account(1006, "long", 150, 9700),
    ]


def make_orders():
    return [
        ReduceOrder(1, 1005, "long", 200),
        ReduceOrder(2, 1001, "short", 100),
        ReduceOrder(3, 1005, "long", 300),
        ReduceOrder(4, 1002, "short", 300),
        ReduceOrder(5, 1005, "long", 100),
    ]


def test_plan_filled_shrinks_orders_from_newest():
    request = LiquidationRequest("LQ-1", "long", 500, 10400, 9600)
    plan = plan_liquidation(make_plan_accounts(), make_orders(), request)
    assert plan["status"] == engine.FILLED
    assert sum(item["reduced"] for item in plan["reductions"]) == 500

    # 空头每手浮盈：1001/1002 均为 100，1003 为 -300、1004 为 -500 不可减。
    # 两户在 30000 价值处反复并列，按编号逐手取：1001 减 300、1002 减 200。
    by_no = {item["account_no"]: item for item in plan["reductions"]}
    assert by_no[1001]["reduced"] == 300
    assert by_no[1002]["reduced"] == 200
    assert by_no[1001]["qty_after"] == 100
    assert by_no[1002]["qty_after"] == 100

    # 1001 减后 100，挂单 100 手，恰好无需缩。
    # 1002 减后 100，挂单 300 -> 超额 200，从最新单 seq 4 缩到 100。
    changes = {item["seq"]: item for item in plan["order_changes"]}
    assert set(changes) == {4}
    assert changes[4]["action"] == "reduced"
    assert changes[4]["qty_before"] == 300
    assert changes[4]["qty_after"] == 100

    # 多头账户未减仓，挂单不动。
    assert all(change["account_no"] != 1005 for change in plan["order_changes"])

    # 按破产价结算：空头 (10500-9600)*300 与 *200。
    assert by_no[1001]["pnl"] == 270_000
    assert by_no[1002]["pnl"] == 180_000
    assert plan["total_pnl"] == 450_000


def test_plan_cancels_order_when_position_reaches_zero():
    request = LiquidationRequest("LQ-1b", "long", 700, 10400, 9600)
    plan = plan_liquidation(make_plan_accounts(), make_orders(), request)
    assert plan["status"] == engine.FILLED
    # 可减合计 700 手：1001 300、1002 200、1003 200（阈值处按编号）。
    by_no = {item["account_no"]: item for item in plan["reductions"]}
    assert sum(item["reduced"] for item in plan["reductions"]) == 700
    assert by_no[1001]["qty_after"] == 0
    changes = {item["seq"]: item for item in plan["order_changes"]}
    # 1001 归零，其挂单 seq 2 必须撤销；1002 也归零，seq 4 撤销。
    assert changes[2]["action"] == "cancelled"
    assert changes[2]["qty_after"] == 0
    assert changes[4]["action"] == "cancelled"


def test_plan_shortage_reports_gap_without_changes():
    request = LiquidationRequest("LQ-2", "long", 900, 10400, 9600)
    plan = plan_liquidation(make_plan_accounts(), make_orders(), request)
    assert plan["status"] == engine.SHORTAGE
    assert plan["available"] == 700
    assert plan["gap"] == 200
    assert plan["reductions"] == []
    assert plan["order_changes"] == []
    assert plan["total_pnl"] == 0


def test_plan_short_order_shrinks_longs_from_newest():
    request = LiquidationRequest("LQ-3", "short", 400, 10000, 10200)
    plan = plan_liquidation(make_plan_accounts(), make_orders(), request)
    assert plan["status"] == engine.FILLED

    # 多头每手浮盈：1005 为 200（600 手，总 120000），1006 为 300（150 手，总 45000）。
    # 逐手贪心在 1005 的剩余总额跌破 45000 后转向 1006，最终 1005 减 390、1006 减 10。
    by_no = {item["account_no"]: item for item in plan["reductions"]}
    assert by_no[1005]["reduced"] == 390
    assert by_no[1006]["reduced"] == 10
    assert by_no[1005]["qty_after"] == 210

    # 1005 挂单合计 600，减后 210 -> 超额 390；从最新单起：seq 5 的 100 手撤单，
    # seq 3 从 300 缩到 10，seq 1 保持 200（未变动，不出现在变动清单）。
    changes = {item["seq"]: item for item in plan["order_changes"]}
    assert changes[5]["action"] == "cancelled"
    assert changes[3]["qty_after"] == 10
    assert 1 not in changes

    # 按破产价 10200 结算多头盈亏。
    assert by_no[1005]["pnl"] == (10200 - 9800) * 390
    assert by_no[1006]["pnl"] == (10200 - 9700) * 10
    assert plan["total_pnl"] == 161_000


def test_plan_random_invariants_match_brute_force():
    rng = random.Random(99)
    for _ in range(500):
        accounts = random_accounts(rng, rng.randint(1, 6))
        orders = []
        seq = 0
        for account in accounts:
            remaining = account.qty
            for _ in range(rng.randint(0, 2)):
                if remaining <= 0:
                    break
                qty = rng.randint(1, remaining) if remaining else 0
                if qty <= 0:
                    continue
                seq += 1
                orders.append(ReduceOrder(seq, account.account_no, account.side, qty))
                remaining -= qty
        mark_price = rng.randint(90, 110)
        direction = rng.choice(engine.SIDES)
        available = eligible_total(accounts, mark_price, direction)
        if available == 0:
            continue
        lots = rng.randint(1, available)
        bankruptcy = rng.randint(80, 130)
        request = LiquidationRequest("LQ", direction, lots, mark_price, bankruptcy)
        plan = plan_liquidation(accounts, orders, request)

        assert plan["status"] == engine.FILLED
        assert sum(item["reduced"] for item in plan["reductions"]) == lots
        assert {item["account_no"]: item["reduced"] for item in plan["reductions"]} == brute_allocate(
            accounts, lots, mark_price, direction
        )

        after = {item["account_no"]: item["qty_after"] for item in plan["reductions"]}
        before_orders = {}
        for order in orders:
            before_orders[order.account_no] = before_orders.get(order.account_no, 0) + order.qty
        cut = {}
        for change in plan["order_changes"]:
            cut[change["account_no"]] = cut.get(change["account_no"], 0) + (
                change["qty_before"] - change["qty_after"]
            )
            assert change["qty_after"] >= 0
            assert change["action"] == ("cancelled" if change["qty_after"] == 0 else "reduced")

        for account in accounts:
            final_qty = after.get(account.account_no, account.qty)
            final_orders = before_orders.get(account.account_no, 0) - cut.get(account.account_no, 0)
            assert final_orders >= 0
            if account.account_no in cut:
                # 只减仓约束：缩单后挂单合计不超过减后仓位。
                assert final_orders <= final_qty
            else:
                assert before_orders.get(account.account_no, 0) <= final_qty

        # 盈亏合计等于逐户结算之和。
        expected_pnl = 0
        for account in accounts:
            if account.account_no in after:
                expected_pnl += settle_pnl(
                    account.side,
                    account.open_price,
                    bankruptcy,
                    account.qty - after[account.account_no],
                )
        assert plan["total_pnl"] == expected_pnl


def test_plan_does_not_mutate_inputs():
    accounts = make_plan_accounts()
    orders = make_orders()
    snapshot_accounts = list(accounts)
    snapshot_orders = list(orders)
    request = LiquidationRequest("LQ-4", "long", 500, 10400, 9600)
    plan_liquidation(accounts, orders, request)
    assert accounts == snapshot_accounts
    assert orders == snapshot_orders
