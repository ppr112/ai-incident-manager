"""Slack button clicks over Socket Mode: record who approved or rejected, then update the message."""
import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

log = logging.getLogger("agent")

APPROVAL_WINDOW = timedelta(minutes=30)
# Comma-separated Slack user IDs allowed to decide. Empty = anyone in the channel.
APPROVERS = {u.strip() for u in os.getenv("SLACK_APPROVERS", "").split(",") if u.strip()}
AUDIT_ACTION = {
    "approved": "approval_granted",
    "rejected": "approval_rejected",
    "expired": "approval_expired",
}
MESSAGE = {
    "approved": "✅ *Approved* by <@{user}>. The executor will run this action.",
    "rejected": "❌ *Rejected* by <@{user}>. No action will be taken.",
    "expired": "⌛ *Expired*: the 30-minute approval window had passed. No action will be taken.",
}


def start(connect, audit, on_approved=None):
    """Connect to Slack in background threads. `connect` and `audit` are main.py's helpers;
    `on_approved(investigation_id, channel, thread_ts)` runs after a valid Approve."""
    if not (os.getenv("SLACK_BOT_TOKEN") and os.getenv("SLACK_APP_TOKEN")):
        log.info("Slack Socket Mode disabled (no tokens)")
        return
    app = App(token=os.environ["SLACK_BOT_TOKEN"])

    def decide(body, client, decision):
        user = body["user"]
        user_id = user["id"]
        user_name = user.get("username") or user.get("name") or user_id
        investigation_id = int(body["actions"][0]["value"])
        channel, ts = body["channel"]["id"], body["message"]["ts"]

        if APPROVERS and user_id not in APPROVERS:
            client.chat_postEphemeral(channel=channel, user=user_id,
                                      text="You are not on the approver list for incident actions.")
            return

        with connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT incident_id, finished_at, recommendation FROM investigations WHERE id = %s",
                (investigation_id,),
            )
            inv = cur.fetchone()
            if inv["finished_at"] + APPROVAL_WINDOW < datetime.now(timezone.utc):
                decision = "expired"
            # "AND decision IS NULL" = first click wins; a second click updates nothing
            cur.execute(
                """UPDATE investigations SET decision = %s, decided_by = %s, decided_at = now()
                   WHERE id = %s AND decision IS NULL RETURNING id""",
                (decision, user_name, investigation_id),
            )
            first = cur.fetchone() is not None
            if first:
                rec = inv["recommendation"] or {}
                audit(cur, inv["incident_id"], f"slack:{user_name}", AUDIT_ACTION[decision], {
                    "investigation_id": investigation_id,
                    "slack_user_id": user_id,
                    "action": rec.get("action"),
                    "revert_commit": rec.get("revert_commit"),
                })

        if not first:
            client.chat_postEphemeral(channel=channel, user=user_id,
                                      text="Someone already decided on this incident.")
            return

        text = MESSAGE[decision].format(user=user_id)
        blocks = [b for b in body["message"]["blocks"] if b.get("type") != "actions"]  # remove the buttons
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
        client.chat_update(channel=channel, ts=ts, blocks=blocks, text=text)
        log.warning("INCIDENT #%s: %s by %s", inv["incident_id"], decision.upper(), user_name)

        if decision == "approved" and on_approved:
            # Run in its own thread: the executor takes seconds, and Slack's handler must return
            threading.Thread(target=on_approved, args=(investigation_id, channel, ts), daemon=True).start()

    @app.action("approve")
    def on_approve(ack, body, client):
        ack()  # tell Slack "received" within 3 seconds, then do the work
        decide(body, client, "approved")

    @app.action("reject")
    def on_reject(ack, body, client):
        ack()
        decide(body, client, "rejected")

    SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"]).connect()  # returns at once; runs in threads
    log.info("Slack Socket Mode connected")
