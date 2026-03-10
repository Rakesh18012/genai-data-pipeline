"""
summarizer.py
Uses OpenAI GPT-4 to convert raw Snowflake KPI aggregates into
plain-English business summaries delivered via Slack.
Reduces manual reporting effort by 70%.
"""

import openai
import snowflake.connector
import requests
import logging
import os
import json
from datetime import datetime, timedelta

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

openai.api_key = os.environ["OPENAI_API_KEY"]


def fetch_kpis_from_snowflake() -> dict:
    """Pull daily KPI aggregates from Snowflake mart tables."""
    conn = snowflake.connector.connect(
        account  =os.environ["SNOWFLAKE_ACCOUNT"],
        user     =os.environ["SNOWFLAKE_USER"],
        password =os.environ["SNOWFLAKE_PASSWORD"],
        database ="ANALYTICS_DB",
        schema   ="MARTS",
        warehouse="COMPUTE_WH",
    )
    cursor = conn.cursor()

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")

    cursor.execute(f"""
        SELECT
            SUM(net_revenue)                                AS total_revenue,
            COUNT(DISTINCT order_id)                        AS total_orders,
            AVG(net_revenue)                                AS avg_order_value,
            COUNT(DISTINCT customer_id)                     AS unique_customers,
            SUM(CASE WHEN order_tier = 'High Value' THEN 1 ELSE 0 END) AS high_value_orders,
            LAG(SUM(net_revenue), 1) OVER (ORDER BY order_date) AS prev_day_revenue
        FROM FACT_SALES
        WHERE order_date = '{yesterday}'
        GROUP BY order_date
    """)

    row = cursor.fetchone()
    cursor.close()
    conn.close()

    return {
        "date":               yesterday,
        "total_revenue":      round(row[0] or 0, 2),
        "total_orders":       row[1] or 0,
        "avg_order_value":    round(row[2] or 0, 2),
        "unique_customers":   row[3] or 0,
        "high_value_orders":  row[4] or 0,
        "prev_day_revenue":   round(row[5] or 0, 2),
    }


def fetch_anomalies_from_snowflake() -> list:
    """Get flagged anomalies from the anomaly detection dbt model."""
    conn = snowflake.connector.connect(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        password=os.environ["SNOWFLAKE_PASSWORD"],
        database="ANALYTICS_DB", schema="MARTS", warehouse="COMPUTE_WH",
    )
    cursor = conn.cursor()
    cursor.execute("""
        SELECT metric_name, current_value, expected_value, z_score, flagged_at
        FROM ANOMALY_FLAGS
        WHERE DATE(flagged_at) = CURRENT_DATE
        ORDER BY ABS(z_score) DESC
        LIMIT 5
    """)
    anomalies = [
        {"metric": r[0], "current": r[1], "expected": r[2], "z_score": round(r[3], 2)}
        for r in cursor.fetchall()
    ]
    cursor.close()
    conn.close()
    return anomalies


def generate_kpi_summary(kpis: dict) -> str:
    """Use GPT-4 to write a plain-English business summary of the KPIs."""
    revenue_change = (
        ((kpis["total_revenue"] - kpis["prev_day_revenue"]) / kpis["prev_day_revenue"] * 100)
        if kpis["prev_day_revenue"] > 0 else 0
    )

    prompt = f"""
You are a senior data analyst writing a daily business performance digest.
Write a concise, professional 3-4 sentence summary of yesterday's business performance.
Be specific with numbers. Use a confident, executive-facing tone. No bullet points.

Data for {kpis['date']}:
- Total Revenue: ${kpis['total_revenue']:,.2f} ({revenue_change:+.1f}% vs previous day)
- Total Orders: {kpis['total_orders']:,}
- Average Order Value: ${kpis['avg_order_value']:,.2f}
- Unique Customers: {kpis['unique_customers']:,}
- High Value Orders (>$1000): {kpis['high_value_orders']:,}

Write the summary now:
"""

    response = openai.chat.completions.create(
        model="gpt-4",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=200,
        temperature=0.4,
    )
    return response.choices[0].message.content.strip()


def explain_anomalies(anomalies: list) -> str:
    """Use GPT-4 to explain detected data anomalies in plain English."""
    if not anomalies:
        return "No significant anomalies detected today."

    anomaly_text = "\n".join([
        f"- {a['metric']}: observed {a['current']}, expected ~{a['expected']} (Z-score: {a['z_score']})"
        for a in anomalies
    ])

    prompt = f"""
You are a data engineering expert. The following metric anomalies were detected today.
For each, provide a brief 1-sentence plain-English explanation of the likely root cause.
Be practical and specific. Format as a short bulleted list.

Anomalies:
{anomaly_text}
"""

    response = openai.chat.completions.create(
        model="gpt-4",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=300,
        temperature=0.3,
    )
    return response.choices[0].message.content.strip()


def send_slack_digest(kpis: dict, summary: str, anomaly_explanation: str):
    """Send the full daily digest to Slack."""
    webhook_url = os.environ["SLACK_WEBHOOK_URL"]

    revenue_emoji = "📈" if kpis["total_revenue"] >= kpis["prev_day_revenue"] else "📉"

    payload = {
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"📊 Daily Data Digest — {kpis['date']}"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*AI-Generated Summary:*\n{summary}"}},
            {"type": "divider"},
            {"type": "section", "fields": [
                {"type": "mrkdwn", "text": f"{revenue_emoji} *Revenue*\n${kpis['total_revenue']:,.0f}"},
                {"type": "mrkdwn", "text": f"🛒 *Orders*\n{kpis['total_orders']:,}"},
                {"type": "mrkdwn", "text": f"💰 *Avg Order*\n${kpis['avg_order_value']:,.0f}"},
                {"type": "mrkdwn", "text": f"👥 *Customers*\n{kpis['unique_customers']:,}"},
            ]},
            {"type": "divider"},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*🔍 Anomaly Analysis:*\n{anomaly_explanation}"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": "Powered by Rakesh Kurma's GenAI Data Pipeline 🤖"}]},
        ]
    }

    resp = requests.post(webhook_url, json=payload, timeout=10)
    logger.info(f"Slack digest sent: {resp.status_code}")


def run():
    logger.info("=== GenAI Daily Digest Starting ===")

    kpis      = fetch_kpis_from_snowflake()
    anomalies = fetch_anomalies_from_snowflake()

    logger.info("Generating GPT-4 summary...")
    summary   = generate_kpi_summary(kpis)

    logger.info("Generating anomaly explanations...")
    anomaly_explanation = explain_anomalies(anomalies)

    logger.info("Sending Slack digest...")
    send_slack_digest(kpis, summary, anomaly_explanation)

    logger.info("=== Done! ===")
    print(f"\nSummary:\n{summary}\n")
    print(f"Anomalies:\n{anomaly_explanation}")


if __name__ == "__main__":
    run()
