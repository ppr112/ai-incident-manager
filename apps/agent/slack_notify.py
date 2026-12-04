"""Post an incident diagnosis to Slack as a Block Kit message."""
import os

from slack_sdk import WebClient

CHANNEL = os.getenv("SLACK_CHANNEL_ID", "")


def enabled() -> bool:
    """Slack is optional: without a token or channel the agent still works and skips posting."""
    return bool(os.getenv("SLACK_BOT_TOKEN") and CHANNEL)


def _client() -> WebClient:
    return WebClient(token=os.environ["SLACK_BOT_TOKEN"])


def _clip(text, limit):
    """Slack rejects long blocks; backticks would break its code formatting."""
    text = str(text or "—").replace("`", "'")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def action_summary(rec: dict) -> str:
    action = rec.get("action", "none")
    if action == "rollback_deployment":
        return f"`{action}` on *{rec.get('service')}*, revert `{rec.get('revert_commit')}`"
    if action == "scale_replicas":
        return f"`{action}` *{rec.get('service')}* to {rec.get('replicas')} replicas"
    if action == "restart_pods":
        return f"`{action}` on *{rec.get('service')}*"
    return f"`{action}`"


def diagnosis_blocks(incident: dict, investigation_id: int, hypothesis: dict,
                     impact: dict, rec: dict) -> list[dict]:
    evidence = "\n".join(
        f"• _{c['source']}_: `{_clip(c['quote'], 150)}`"
        for c in hypothesis.get("citations", [])[:4]
    )
    error_now = impact.get("checkout_error_rate_now")
    failing = impact.get("failing_checkouts_per_minute")
    ongoing = "yes" if impact.get("ongoing") else "no"
    if impact.get("ongoing_basis", "metrics") != "metrics":
        ongoing += f" ({impact['ongoing_basis']})"
    impact_line = (
        f"*Ongoing:* {ongoing} · "
        f"*Checkout errors:* {'unknown' if error_now is None else f'{error_now:.0%}'} now · "
        f"*Failing checkouts:* {'unknown' if failing is None else f'~{failing}/min'}"
    )
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": _clip(
            f"🚨 Incident #{incident['id']}: {incident['alertname']} on {incident['service']}", 150)}},
        {"type": "section", "text": {"type": "mrkdwn", "text":
            f"*Root cause* (confidence: *{hypothesis.get('confidence', '?')}*)\n"
            f"{_clip(hypothesis.get('root_cause') or hypothesis.get('error'), 2500)}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": impact_line}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Evidence*\n{evidence or '—'}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text":
            f"*Recommended action:* {action_summary(rec)} · *Risk:* {rec.get('risk', '?')}\n"
            f"{_clip(rec.get('reason'), 1500)}"}},
    ]
    if rec.get("requires_approval"):  # decided by the policy table in code, not by the model
        blocks.append({"type": "actions", "block_id": "approval", "elements": [
            {"type": "button", "style": "primary", "action_id": "approve",
             "text": {"type": "plain_text", "text": "Approve"}, "value": str(investigation_id),
             "confirm": {   # a second "are you sure?" dialog before anything runs
                 "title": {"type": "plain_text", "text": "Run this action?"},
                 "text": {"type": "mrkdwn", "text": action_summary(rec)},
                 "confirm": {"type": "plain_text", "text": "Run it"},
                 "deny": {"type": "plain_text", "text": "Cancel"}}},
            {"type": "button", "style": "danger", "action_id": "reject",
             "text": {"type": "plain_text", "text": "Reject"}, "value": str(investigation_id)},
        ]})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"Investigation {investigation_id} · approval expires in 30 minutes · "
        f"model {hypothesis.get('model', '?')}"}]})
    return blocks


def post_thread_reply(channel: str, thread_ts: str, text: str, broadcast: bool = True) -> str:
    """Reply under a diagnosis message; with broadcast, show the reply in the channel too.

    Replying in the thread keeps one incident's whole story in one place, and needs only
    chat:write (editing the original would mean reading it back, an extra permission)."""
    response = _client().chat_postMessage(
        channel=channel, thread_ts=thread_ts, reply_broadcast=broadcast, text=text
    )
    return response["ts"]


def post_diagnosis(incident, investigation_id, hypothesis, impact, rec) -> str:
    """Post the message; return its ts (Slack's message ID) so it can be updated later."""
    response = _client().chat_postMessage(
        channel=CHANNEL,
        text=f"Incident #{incident['id']}: {_clip(hypothesis.get('root_cause'), 200)}",  # notification text
        blocks=diagnosis_blocks(incident, investigation_id, hypothesis, impact, rec),
    )
    return response["ts"]
