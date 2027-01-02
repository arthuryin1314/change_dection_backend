"""Collect actual HTTP message counts and operation identifiers for #108."""

import json


INBOX = "/api/notifications"


def data(response, *codes):
    assert response.status_code in (codes or (200,)), response.text
    return response.json()["data"]


def inbox(env):
    messages = data(env.client.get(INBOX))["items"]
    unread = data(env.client.get(f"{INBOX}/unread"))["unread_count"]
    return messages, unread


def print_entry(env, stage, operation_type, business_id, request_id, before, after, expected, *, target=None, **observed):
    before_messages, before_unread = before
    after_messages, after_unread = after
    known = {item["id"] for item in before_messages}
    received = [item for item in after_messages if item["id"] not in known]
    unread_delta = after_unread - before_unread
    assert len(received) == unread_delta == expected
    evidence = {"scenario": stage, "operation_type": operation_type, "business_id": business_id, "request_id": request_id,
                "actor": env.user.id, "expected_messages": expected, "observed_messages": len(received),
                "observed_unread_delta": unread_delta, **observed}
    if received:
        message, = received
        # The HTTP feed deliberately omits internal operation IDs and recipient IDs.
        with env.connection.cursor() as cursor:
            cursor.execute("SELECT operation_id, recipient_id FROM operation_notifications WHERE id=%s", (message["id"],))
            operation_id, recipient = cursor.fetchone()
        assert (recipient, message["operation_type"]) == (env.user.id, operation_type)
        evidence.update(operation_id=str(operation_id), recipient=recipient, message_id=message["id"],
                        outcome=message["outcome"], reason=message["reason"], target=target)
    print("TICKET108 " + json.dumps(evidence, ensure_ascii=False))
