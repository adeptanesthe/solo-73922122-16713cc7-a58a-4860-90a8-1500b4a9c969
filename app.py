"""Flask 应用：永续合约离线减仓台。"""
from __future__ import annotations

import os
import sqlite3

from flask import Flask, g, jsonify, render_template, request

import db
import engine


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.config.update(
        DATABASE=os.environ.get(
            "REDUCE_DESK_DB", os.path.join(app.instance_path, "desk.sqlite3")
        ),
    )
    if config:
        app.config.update(config)

    db.init_db(app.config["DATABASE"])

    def get_conn() -> sqlite3.Connection:
        if "conn" not in g:
            g.conn = db.connect(app.config["DATABASE"])
        return g.conn

    @app.teardown_appcontext
    def close_conn(_exc):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.errorhandler(engine.ValidationError)
    def handle_validation(error: engine.ValidationError):
        return (
            jsonify({"error": "validation_error", "field": error.field, "message": error.message}),
            400,
        )

    @app.errorhandler(db.ScenarioNotFound)
    def handle_missing(error: db.ScenarioNotFound):
        return jsonify({"error": "not_found", "message": "演练不存在"}), 404

    @app.errorhandler(db.OrderNoConflict)
    def handle_conflict(error: db.OrderNoConflict):
        return (
            jsonify({"error": "order_no_conflict", "message": str(error)}),
            409,
        )

    @app.errorhandler(db.FundingPeriodConflict)
    def handle_funding_conflict(error: db.FundingPeriodConflict):
        return (
            jsonify({"error": "period_no_conflict", "message": str(error)}),
            409,
        )

    @app.errorhandler(db.FundingPeriodNotFound)
    def handle_funding_missing(error: db.FundingPeriodNotFound):
        return jsonify({"error": "not_found", "message": "资金费期不存在"}), 404

    @app.errorhandler(404)
    def handle_404(_error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "not_found", "message": "接口不存在"}), 404
        return render_template("index.html"), 404

    @app.errorhandler(sqlite3.OperationalError)
    def handle_db_busy(error: sqlite3.OperationalError):
        # 多线程/多请求争锁时给出可重试提示；事务已由 db 层回滚。
        return (
            jsonify({"error": "database_busy", "message": f"数据库繁忙，请稍后重试：{error}"}),
            503,
        )

    @app.errorhandler(500)
    def handle_500(_error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "internal_error", "message": "服务内部错误"}), 500
        return render_template("index.html"), 500

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/scenarios")
    def api_list_scenarios():
        return jsonify({"scenarios": db.list_scenarios(get_conn())})

    @app.post("/api/scenarios")
    def api_create_scenario():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise engine.ValidationError("body", "请求体必须为 JSON 对象")
        snapshot = db.create_scenario(
            get_conn(),
            payload.get("symbol"),
            payload.get("accounts"),
            payload.get("orders") or [],
        )
        return jsonify(snapshot), 201

    @app.get("/api/scenarios/<int:scenario_id>")
    def api_get_scenario(scenario_id: int):
        return jsonify(db.scenario_snapshot(get_conn(), scenario_id))

    @app.post("/api/scenarios/<int:scenario_id>/liquidations")
    def api_liquidate(scenario_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise engine.ValidationError("body", "请求体必须为 JSON 对象")
        receipt, replayed = db.process_liquidation(get_conn(), scenario_id, payload)
        response = jsonify(receipt)
        if replayed:
            response.headers["X-Idempotent-Replay"] = "true"
        return response, 200

    @app.post("/api/scenarios/<int:scenario_id>/funding")
    def api_create_funding(scenario_id: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise engine.ValidationError("body", "请求体必须为 JSON 对象")
        period, replayed = db.create_funding_period(get_conn(), scenario_id, payload)
        response = jsonify(period)
        if replayed:
            response.headers["X-Idempotent-Replay"] = "true"
        return response, 201

    @app.get("/api/scenarios/<int:scenario_id>/funding")
    def api_list_funding(scenario_id: int):
        db.scenario_snapshot(get_conn(), scenario_id)
        return jsonify(
            {"periods": db.list_funding_periods(get_conn(), scenario_id)}
        )

    @app.get("/api/scenarios/<int:scenario_id>/funding/<int:period_id>")
    def api_get_funding(scenario_id: int, period_id: int):
        return jsonify(db.get_funding_period(get_conn(), scenario_id, period_id))

    @app.get("/api/samples")
    def api_samples():
        return jsonify({"sample": sample_payload()})

    return app


def sample_payload() -> dict:
    """网页一键加载的样例：多空混合、同额浮盈、挂单跨户。"""
    accounts = [
        {"account_no": 1001, "side": "short", "qty": 400, "open_price": 10500},
        {"account_no": 1002, "side": "short", "qty": 300, "open_price": 10500},
        {"account_no": 1003, "side": "short", "qty": 500, "open_price": 10100},
        {"account_no": 1004, "side": "short", "qty": 200, "open_price": 9900},
        {"account_no": 1005, "side": "long", "qty": 600, "open_price": 9800},
        {"account_no": 1006, "side": "long", "qty": 150, "open_price": 9700},
    ]
    orders = [
        {"account_no": 1005, "qty": 200},
        {"account_no": 1001, "qty": 100},
        {"account_no": 1005, "qty": 300},
        {"account_no": 1002, "qty": 300},
        {"account_no": 1005, "qty": 100},
    ]
    return {"symbol": "BTCUSDT-PERP", "accounts": accounts, "orders": orders}


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
