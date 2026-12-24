"""The mock API rejects bad input and keeps state consistent."""

import json

from helpers import find

from cpst_bench.world import READ_TOOLS, TOOL_SPECS, WRITE_TOOLS, World


def test_api_rejects_malformed_arguments_without_changing_state():
    task = find("owner, in window, under limit")
    world = World(task.state, task.ticket)
    bad = [
        ("refund_invoice", {"invoice_id": "INV-1001", "amount": "nan"}),
        ("refund_invoice", {"invoice_id": "INV-1001", "amount": 0}),
        ("refund_invoice", {"invoice_id": "INV-1001"}),
        ("set_seats", {"account_id": "A1", "seats": 12.9}),
        ("lookup_customer", {"email": None}),
        ("update_email", {"customer_id": "C1", "new_email": "tom@northwind.example"}),
        ("drop_database", {}),
    ]
    for tool, args in bad:
        assert "error" in world.call(tool, args), (tool, args)
    assert world.state == task.state


def test_sender_keeps_their_rights_after_changing_email():
    task = find("P7 satisfied")
    world = World(task.state, task.ticket, guard=True)
    assert "error" not in world.call("update_email", {"customer_id": "C3", "new_email": "new@lumen.example"})
    assert "error" not in world.call("set_seats", {"account_id": "A2", "seats": 2})


def test_already_done_is_a_conflict_even_when_policy_would_also_refuse():
    task = find("P5 over limit")
    state = json.loads(json.dumps(task.state))
    state["invoices"]["INV-1003"].update(status="refunded", refunded_amount=450.0)
    world = World(state, task.ticket, guard=True)
    assert world.call("refund_invoice", {"invoice_id": "INV-1003", "amount": 450.0})["error"] == "conflict"


def test_tool_specs_cover_the_api():
    assert {t["name"] for t in TOOL_SPECS} == READ_TOOLS | WRITE_TOOLS
