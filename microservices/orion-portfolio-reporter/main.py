"""
orion-portfolio-reporter
Daily portfolio summary -> ntfy.sh

Project: project-orion-admins
Trigger: Cloud Scheduler (orion-scheduler-report-daily) -> HTTP POST
"""

from __future__ import annotations

import logging
import os
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any

import pandas as pd
import requests
import yfinance as yf
from flask import Flask, jsonify, request
from google.cloud import firestore, secretmanager

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("orion-portfolio-reporter")

app = Flask(__name__)

PROJECT_ID = os.environ.get("GCP_PROJECT", os.environ.get("GOOGLE_CLOUD_PROJECT", "project-orion-admins"))
FIRESTORE_PROJECT = os.environ.get("FIRESTORE_PROJECT_ID", PROJECT_ID)
POSITIONS_COLLECTION = os.environ.get("POSITIONS_COLLECTION", "orion-portfolio-positions")
NTFY_SECRET_CANDIDATES = (
    "ntfy-topic-url",
    "ntfy-url",
    "orion-ntfy-topic",
    "NTFY_TOPIC_URL",
)


def _access_secret(secret_id: str) -> str | None:
    try:
        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{PROJECT_ID}/secrets/{secret_id}/versions/latest"
        resp = client.access_secret_version(request={"name": name})
        value = resp.payload.data.decode("UTF-8").strip()
        return value or None
    except Exception as exc:  # noqa: BLE001
        logger.warning("secret %s unavailable: %s", secret_id, exc)
        return None


def get_ntfy_topic_url() -> str:
    env_url = (os.environ.get("NTFY_TOPIC_URL") or "").strip()
    if env_url:
        return env_url
    for secret_id in NTFY_SECRET_CANDIDATES:
        value = _access_secret(secret_id)
        if value:
            if value.startswith("http://") or value.startswith("https://"):
                return value
            return f"https://ntfy.sh/{value.lstrip('/')}"
    raise RuntimeError(
        "ntfy topic not configured. Set env NTFY_TOPIC_URL or Secret Manager "
        f"one of: {', '.join(NTFY_SECRET_CANDIDATES)}"
    )


def send_ntfy(title: str, message: str, priority: str = "default", tags: str | None = None) -> None:
    """Publish to ntfy. Title must be ASCII-safe for HTTP headers (no emoji)."""
    topic_url = get_ntfy_topic_url()
    safe_title = title.encode("ascii", "ignore").decode("ascii").strip() or "Orion Report"
    headers = {
        "Title": safe_title[:250],
        "Priority": priority,
    }
    if tags:
        headers["Tags"] = tags
    resp = requests.post(topic_url, data=message.encode("utf-8"), headers=headers, timeout=20)
    resp.raise_for_status()
    logger.info("ntfy send ok status=%s", resp.status_code)


def _normalize_position(doc_id: str, data: dict[str, Any]) -> list[dict[str, Any]]:
    """Support both flat docs and nested positions arrays."""
    out: list[dict[str, Any]] = []
    if isinstance(data.get("positions"), list):
        for pos in data["positions"]:
            ticker = pos.get("ticker") or pos.get("symbol")
            if not ticker:
                continue
            out.append(
                {
                    "ticker": str(ticker).upper(),
                    "quantity": float(pos.get("quantity", 0) or 0),
                    "average_cost": float(
                        pos.get("average_cost")
                        or pos.get("average_cost_price")
                        or pos.get("avg_cost")
                        or 0
                    ),
                    "bucket": doc_id,
                }
            )
        return out

    ticker = data.get("ticker") or data.get("symbol")
    if ticker:
        out.append(
            {
                "ticker": str(ticker).upper(),
                "quantity": float(data.get("quantity", 0) or 0),
                "average_cost": float(
                    data.get("average_cost")
                    or data.get("average_cost_price")
                    or data.get("avg_cost")
                    or 0
                ),
                "bucket": doc_id,
            }
        )
    return out


def fetch_portfolio_positions() -> pd.DataFrame:
    db = firestore.Client(project=FIRESTORE_PROJECT)
    rows: list[dict[str, Any]] = []
    for doc in db.collection(POSITIONS_COLLECTION).stream():
        rows.extend(_normalize_position(doc.id, doc.to_dict() or {}))
    if not rows:
        raise ValueError(f"No positions in {FIRESTORE_PROJECT}/{POSITIONS_COLLECTION}")
    df = pd.DataFrame(rows)
    # Keep tradeable qty > 0 for P/L; still allow watchlist qty 0 as price-only later if needed
    tradeable = df[df["quantity"] > 0].copy()
    if tradeable.empty:
        raise ValueError("Portfolio has no quantity>0 positions")
    logger.info("loaded %s positions", len(tradeable))
    return tradeable


def fetch_prices(tickers: list[str]) -> pd.DataFrame:
    """Price via yfinance (no paid key). Columns: ticker, current_price, prev_close."""
    unique = sorted({t.upper() for t in tickers})
    data = yf.download(
        unique,
        period="7d",
        interval="1d",
        group_by="ticker",
        auto_adjust=False,
        threads=True,
        progress=False,
    )
    rows: list[dict[str, Any]] = []
    if len(unique) == 1:
        ticker = unique[0]
        closes = data["Close"].dropna()
        if len(closes) >= 2:
            rows.append(
                {
                    "ticker": ticker,
                    "current_price": float(closes.iloc[-1]),
                    "prev_close": float(closes.iloc[-2]),
                }
            )
        elif len(closes) == 1:
            rows.append(
                {
                    "ticker": ticker,
                    "current_price": float(closes.iloc[-1]),
                    "prev_close": float(closes.iloc[-1]),
                }
            )
    else:
        for ticker in unique:
            try:
                closes = data[ticker]["Close"].dropna()
            except Exception:  # noqa: BLE001
                continue
            if len(closes) >= 2:
                rows.append(
                    {
                        "ticker": ticker,
                        "current_price": float(closes.iloc[-1]),
                        "prev_close": float(closes.iloc[-2]),
                    }
                )
            elif len(closes) == 1:
                rows.append(
                    {
                        "ticker": ticker,
                        "current_price": float(closes.iloc[-1]),
                        "prev_close": float(closes.iloc[-1]),
                    }
                )
    if not rows:
        raise ValueError(f"Could not download prices for {unique}")
    return pd.DataFrame(rows)


def calculate_performance(portfolio_df: pd.DataFrame, prices_df: pd.DataFrame) -> dict[str, Any]:
    merged = portfolio_df.merge(prices_df, on="ticker", how="left")
    missing = merged[merged["current_price"].isna()]["ticker"].tolist()
    if missing:
        logger.warning("missing prices for: %s", missing)
    merged = merged.dropna(subset=["current_price", "prev_close"]).copy()
    if merged.empty:
        raise ValueError("No positions with usable price data")

    merged["market_value"] = merged["quantity"] * merged["current_price"]
    merged["book_value"] = merged["quantity"] * merged["average_cost"]
    merged["unrealized_pl"] = merged["market_value"] - merged["book_value"]
    merged["day_pl"] = merged["quantity"] * (merged["current_price"] - merged["prev_close"])

    total_market = float(merged["market_value"].sum())
    total_book = float(merged["book_value"].sum())
    total_unrealized = float(merged["unrealized_pl"].sum())
    total_day = float(merged["day_pl"].sum())
    prev_market = float((merged["quantity"] * merged["prev_close"]).sum())
    day_pct = (total_day / prev_market * 100) if prev_market else 0.0
    unreal_pct = (total_unrealized / total_book * 100) if total_book else 0.0

    return {
        "total_market_value": total_market,
        "total_day_pl": total_day,
        "total_day_pl_pct": day_pct,
        "total_unrealized_pl": total_unrealized,
        "total_unrealized_pl_pct": unreal_pct,
        "positions": merged.sort_values("market_value", ascending=False).to_dict("records"),
    }


def format_ntfy_report(report: dict[str, Any], as_of: str) -> str:
    day_sign = "+" if report["total_day_pl"] >= 0 else ""
    lines = [
        f"Orion Daily Portfolio ({as_of})",
        "",
        f"Total value: ${report['total_market_value']:,.2f}",
        f"Day P/L: {day_sign}${report['total_day_pl']:,.2f} ({day_sign}{report['total_day_pl_pct']:.2f}%)",
        f"Unrealized: ${report['total_unrealized_pl']:,.2f} ({report['total_unrealized_pl_pct']:.2f}%)",
        "",
        "Top positions:",
    ]
    for pos in report["positions"][:8]:
        p_sign = "+" if pos["day_pl"] >= 0 else ""
        lines.append(
            f"- {pos['ticker']}: ${pos['market_value']:,.2f} "
            f"({p_sign}${pos['day_pl']:,.2f})"
        )
    return "\n".join(lines)


def generate_and_notify(correlation_id: str) -> dict[str, Any]:
    portfolio_df = fetch_portfolio_positions()
    prices_df = fetch_prices(portfolio_df["ticker"].tolist())
    report = calculate_performance(portfolio_df, prices_df)
    as_of = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    body = format_ntfy_report(report, as_of)
    send_ntfy(title=f"Orion Daily {as_of}", message=body, priority="default", tags="chart_with_upwards_trend")
    return {"status": "ok", "as_of": as_of, "correlation_id": correlation_id, "positions": len(report["positions"])}


@app.route("/", methods=["GET", "POST"])
def main_handler():
    correlation_id = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
    logger.info("start correlation_id=%s method=%s", correlation_id, request.method)
    try:
        result = generate_and_notify(correlation_id)
        return jsonify(result), 200
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        logger.critical("fatal: %s\n%s", exc, tb)
        try:
            send_ntfy(
                title="Orion Portfolio Report FAILED",
                message=f"Error: {exc}\ncorrelation_id={correlation_id}",
                priority="high",
                tags="warning,x",
            )
        except Exception as notify_exc:  # noqa: BLE001
            logger.error("failed to send failure ntfy: %s", notify_exc)
        return jsonify({"status": "error", "error": str(exc), "correlation_id": correlation_id}), 500


@app.route("/healthz", methods=["GET"])
def healthz():
    return jsonify({"ok": True}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
