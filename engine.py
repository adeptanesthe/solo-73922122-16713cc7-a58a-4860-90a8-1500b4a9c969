"""永续合约穿仓减仓的纯计算层。

所有金额均为整数分，合约乘数固定为 1，手数为整数。
本模块不访问数据库，便于单独测试与穷举对拍。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

LONG = "long"
SHORT = "short"
SIDES = (LONG, SHORT)
OPPOSITE = {LONG: SHORT, SHORT: LONG}

FILLED = "filled"
SHORTAGE = "shortage"

CUTOFF_OPENING = "opening"
CUTOFF_RECEIPT = "receipt"
CUTOFF_TYPES = (CUTOFF_OPENING, CUTOFF_RECEIPT)

ENTRY_ACCOUNT = "account"
ENTRY_CLEARING = "clearing"

_INT_RE = re.compile(r"^[+-]?\d+$")


class ValidationError(ValueError):
    """录入内容不合法。"""

    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


@dataclass(frozen=True)
class Account:
    account_no: int
    side: str
    qty: int
    open_price: int


@dataclass(frozen=True)
class ReduceOrder:
    seq: int
    account_no: int
    side: str
    qty: int


@dataclass(frozen=True)
class LiquidationRequest:
    order_no: str
    direction: str
    lots: int
    mark_price: int
    bankruptcy_price: int

    def as_payload(self) -> dict:
        """幂等比较所用的规范载荷。"""
        return {
            "order_no": self.order_no,
            "direction": self.direction,
            "lots": self.lots,
            "mark_price": self.mark_price,
            "bankruptcy_price": self.bankruptcy_price,
        }


@dataclass(frozen=True)
class FundingRequest:
    period_no: str
    settle_price: int
    rate_bps: int
    cutoff_type: str
    cutoff_receipt_no: Optional[int] = None

    def as_payload(self) -> dict:
        """幂等比较所用的规范载荷（不含 cutoff_type 时按对象比较，见下）。"""
        return {
            "period_no": self.period_no,
            "settle_price": self.settle_price,
            "rate_bps": self.rate_bps,
            "cutoff_type": self.cutoff_type,
            "cutoff_receipt_no": self.cutoff_receipt_no,
        }


@dataclass
class Allocation:
    status: str
    allocations: Dict[int, int]
    available: int
    opposite_total: int
    gap: int
    threshold: Optional[int]


def _int_field(value, field: str, *, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        raise ValidationError(field, "必须为整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _INT_RE.match(value.strip()):
        number = int(value.strip())
    else:
        raise ValidationError(field, "必须为整数")
    if minimum is not None and number < minimum:
        raise ValidationError(field, f"不得小于 {minimum}")
    return number


def _side_field(value, field: str = "direction") -> str:
    if value not in SIDES:
        raise ValidationError(field, "方向只能为 long（多）或 short（空）")
    return value


def _text_field(value, field: str, *, max_length: int) -> str:
    if not isinstance(value, str):
        raise ValidationError(field, "必须为文本")
    text = value.strip()
    if not text:
        raise ValidationError(field, "不得为空")
    if len(text) > max_length:
        raise ValidationError(field, f"长度不得超过 {max_length}")
    return text


def normalize_symbol(value) -> str:
    return _text_field(value, "symbol", max_length=32)


def normalize_account(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValidationError("account", "账户必须为对象")
    return {
        "account_no": _int_field(payload.get("account_no"), "account_no", minimum=1),
        "side": _side_field(payload.get("side"), "side"),
        "qty": _int_field(payload.get("qty"), "qty", minimum=1),
        "open_price": _int_field(payload.get("open_price"), "open_price", minimum=0),
    }


def normalize_order(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValidationError("order", "挂单必须为对象")
    return {
        "account_no": _int_field(payload.get("account_no"), "account_no", minimum=1),
        "qty": _int_field(payload.get("qty"), "qty", minimum=1),
    }


def normalize_liquidation(payload: dict) -> LiquidationRequest:
    if not isinstance(payload, dict):
        raise ValidationError("request", "穿仓单必须为对象")
    raw_no = payload.get("order_no")
    if isinstance(raw_no, int) and not isinstance(raw_no, bool):
        raw_no = str(raw_no)
    order_no = _text_field(raw_no, "order_no", max_length=64)
    return LiquidationRequest(
        order_no=order_no,
        direction=_side_field(payload.get("direction")),
        lots=_int_field(payload.get("lots"), "lots", minimum=1),
        mark_price=_int_field(payload.get("mark_price"), "mark_price", minimum=0),
        bankruptcy_price=_int_field(payload.get("bankruptcy_price"), "bankruptcy_price", minimum=0),
    )


def normalize_funding(payload: dict) -> FundingRequest:
    """校验资金费补记请求；期号允许整数或文本，统一按文本比较。"""
    if not isinstance(payload, dict):
        raise ValidationError("request", "资金费补记必须为对象")
    raw_period = payload.get("period_no")
    if isinstance(raw_period, int) and not isinstance(raw_period, bool):
        raw_period = str(raw_period)
    period_no = _text_field(raw_period, "period_no", max_length=64)

    cutoff_type = payload.get("cutoff_type")
    if cutoff_type not in CUTOFF_TYPES:
        raise ValidationError(
            "cutoff_type", "截点只能为 opening（开场）或 receipt（既有回执）"
        )
    cutoff_receipt_no: Optional[int] = None
    if cutoff_type == CUTOFF_RECEIPT:
        cutoff_receipt_no = _int_field(
            payload.get("cutoff_receipt_no"), "cutoff_receipt_no", minimum=1
        )

    return FundingRequest(
        period_no=period_no,
        settle_price=_int_field(payload.get("settle_price"), "settle_price", minimum=0),
        rate_bps=_int_field(payload.get("rate_bps"), "rate_bps"),
        cutoff_type=cutoff_type,
        cutoff_receipt_no=cutoff_receipt_no,
    )


def funding_fee(qty: int, settle_price: int, rate_bps: int) -> int:
    """单户本期资金费绝对值（分）：每手 × 计费价 × |费率| / 10000，舍去不足一分。

    乘数固定为 1；先乘后除，避免整数提前截断。
    """
    return (qty * settle_price * abs(rate_bps)) // 10000


def funding_amount(side: str, fee: int, rate_bps: int) -> int:
    """把绝对费额换成有符号收付：正数为收取，负数为支付。

    正费率多头付、空头收；负费率反向；零费率不产生收付。
    """
    if rate_bps == 0:
        return 0
    long_pays = rate_bps > 0
    if side == LONG:
        return -fee if long_pays else fee
    return fee if long_pays else -fee


def plan_funding(positions: Iterable[Tuple[int, str, int]], settle_price: int, rate_bps: int) -> dict:
    """按截点仓位生成逐户资金费分录与清算账户差额。

    ``positions`` 为 ``(account_no, side, qty_at_cutoff)``；手数非正的账户
    不产生分录。每户费额独立向下取整（舍去不足一分），清算账户记入
    ``-净额``，使本期逐户分录与清算分录合计为 0。
    """
    if settle_price < 0:
        raise ValidationError("settle_price", "不得小于 0")

    entries: List[dict] = []
    net_amount = 0
    total_fee = 0
    for account_no, side, qty in sorted(positions, key=lambda item: item[0]):
        if qty <= 0:
            continue
        fee = funding_fee(qty, settle_price, rate_bps)
        amount = funding_amount(side, fee, rate_bps)
        entries.append(
            {
                "account_no": account_no,
                "side": side,
                "qty": qty,
                "fee": fee,
                "amount": amount,
            }
        )
        total_fee += fee
        net_amount += amount

    return {
        "entries": entries,
        "account_count": len(entries),
        "total_fee": total_fee,
        "net_amount": net_amount,
        "clearing_amount": -net_amount,
    }



def per_lot_profit(side: str, open_price: int, mark_price: int) -> int:
    """按标记价计算的单手浮盈（空头：开仓价 - 标记价；多头反之）。"""
    if side == SHORT:
        return open_price - mark_price
    return mark_price - open_price


def settle_pnl(side: str, open_price: int, bankruptcy_price: int, qty: int) -> int:
    """按破产价结算的盈亏（整数分，乘数为 1）。"""
    if side == SHORT:
        return (open_price - bankruptcy_price) * qty
    return (bankruptcy_price - open_price) * qty


def allocate_reductions(
    accounts: Iterable[Account],
    lots: int,
    mark_price: int,
    bankrupt_direction: str,
) -> Allocation:
    """在反向仓位中逐手挑选剩余浮盈总额最高且为正的账户。

    逐手贪心的选取序列，等价于在所有账户的 ``每手浮盈 * k``
    （k = 1..持仓手数）多重集合中取最大的 lots 个值。因此不必逐手枚举，
    用阈值二分即可在 O(账户数 * log(最大浮盈)) 内得到每户减仓量。

    平局规则：浮盈同额时取编号较小的账户；同一账户内部，剩余浮盈随
    减仓手数递减，因此自然先取大值。
    """
    if lots <= 0:
        raise ValidationError("lots", "待减手数必须为正整数")
    opposite = OPPOSITE[bankrupt_direction]

    eligible: List[Tuple[int, int, int]] = []  # (account_no, qty, 每手浮盈)
    opposite_total = 0
    for account in accounts:
        if account.side != opposite or account.qty <= 0:
            continue
        opposite_total += account.qty
        profit = per_lot_profit(account.side, account.open_price, mark_price)
        if profit > 0:
            eligible.append((account.account_no, account.qty, profit))

    available = sum(qty for _, qty, _ in eligible)
    if available < lots:
        return Allocation(
            status=SHORTAGE,
            allocations={},
            available=available,
            opposite_total=opposite_total,
            gap=lots - available,
            threshold=None,
        )

    def count_at_least(value: int) -> int:
        """多重集合中 >= value 的个数（value <= 0 时为全部）。"""
        if value <= 0:
            return available
        total = 0
        for _, qty, profit in eligible:
            total += max(0, qty - (value - 1) // profit)
        return total

    max_value = max(qty * profit for _, qty, profit in eligible)

    # 找到满足 count_at_least(t) >= lots 的最大 t，即入选的最低价。
    low, high, threshold = 1, max_value, 1
    while low <= high:
        mid = (low + high) // 2
        if count_at_least(mid) >= lots:
            threshold = mid
            low = mid + 1
        else:
            high = mid - 1

    allocations: Dict[int, int] = {}
    boundary: List[int] = []
    for account_no, qty, profit in eligible:
        # 严格大于阈值的部分：每手浮盈 * k > threshold。
        taken = max(0, qty - threshold // profit)
        if taken:
            allocations[account_no] = taken
        # 恰好等于阈值的一手，留给最后按编号补足。
        if threshold % profit == 0 and 0 < threshold // profit <= qty:
            boundary.append(account_no)

    already = count_at_least(threshold + 1)
    need = lots - already
    if need > len(boundary):  # 理论上不可能，守住分配总和。
        raise AssertionError(
            f"allocation boundary mismatch: need={need}, boundary={len(boundary)}"
        )
    for account_no in sorted(boundary)[:need]:
        allocations[account_no] = allocations.get(account_no, 0) + 1

    if sum(allocations.values()) != lots:  # pragma: no cover - 防御性校验
        raise AssertionError("allocation sum mismatch")

    return Allocation(
        status=FILLED,
        allocations=allocations,
        available=available,
        opposite_total=opposite_total,
        gap=0,
        threshold=threshold,
    )


def plan_liquidation(
    accounts: Sequence[Account],
    orders: Sequence[ReduceOrder],
    request: LiquidationRequest,
) -> dict:
    """生成一份穿仓单的完整处理方案，不修改入参、不落库。

    足额时给出每户减仓量、按破产价结算的盈亏，以及减仓后只减仓挂单的
    收缩方案（从最新单起缩去超额，归零即撤）。不足时只报缺口。
    """
    allocation = allocate_reductions(
        accounts, request.lots, request.mark_price, request.direction
    )

    result: dict = {
        "status": allocation.status,
        "available": allocation.available,
        "opposite_total": allocation.opposite_total,
        "filled": request.lots if allocation.status == FILLED else 0,
        "gap": allocation.gap,
        "threshold": allocation.threshold,
        "reductions": [],
        "order_changes": [],
        "total_pnl": 0,
    }
    if allocation.status == SHORTAGE:
        return result

    by_no = {account.account_no: account for account in accounts}
    qty_after: Dict[int, int] = {account.account_no: account.qty for account in accounts}
    total_pnl = 0

    for account_no in sorted(allocation.allocations):
        account = by_no[account_no]
        reduced = allocation.allocations[account_no]
        after = account.qty - reduced
        qty_after[account_no] = after
        pnl = settle_pnl(
            account.side, account.open_price, request.bankruptcy_price, reduced
        )
        total_pnl += pnl
        result["reductions"].append(
            {
                "account_no": account.account_no,
                "side": account.side,
                "qty_before": account.qty,
                "reduced": reduced,
                "qty_after": after,
                "open_price": account.open_price,
                "mark_profit_per_lot": per_lot_profit(
                    account.side, account.open_price, request.mark_price
                ),
                "settle_price": request.bankruptcy_price,
                "pnl": pnl,
            }
        )

    # 只减仓挂单收缩：逐户比较减后仓位与挂单合计，从最新（seq 最大）单起缩。
    orders_by_account: Dict[int, List[ReduceOrder]] = {}
    for order in orders:
        orders_by_account.setdefault(order.account_no, []).append(order)

    for account in sorted(accounts, key=lambda item: item.account_no):
        side_orders = [
            order
            for order in orders_by_account.get(account.account_no, [])
            if order.side == account.side
        ]
        if not side_orders:
            continue
        remaining = qty_after.get(account.account_no, account.qty)
        excess = sum(order.qty for order in side_orders) - remaining
        if excess <= 0:
            continue
        for order in sorted(side_orders, key=lambda item: item.seq, reverse=True):
            if excess <= 0:
                break
            cut = min(order.qty, excess)
            new_qty = order.qty - cut
            excess -= cut
            result["order_changes"].append(
                {
                    "seq": order.seq,
                    "account_no": order.account_no,
                    "side": order.side,
                    "qty_before": order.qty,
                    "qty_after": new_qty,
                    "action": "cancelled" if new_qty == 0 else "reduced",
                }
            )

    result["order_changes"].sort(key=lambda item: item["seq"])
    result["total_pnl"] = total_pnl
    return result
