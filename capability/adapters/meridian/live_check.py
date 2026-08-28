"""One live MERIDIAN CORE run. Usage: python -m capability.adapters.meridian.live_check [balance|missing|hold|lastname|update]"""

from __future__ import annotations

import sys

from ...cli import _load_env
from ...mcp.invoke import invoke, result_as_tool_content


def main(argv: list[str] | None = None) -> int:
    _load_env()
    which = (argv or sys.argv[1:] or ["balance"])[0]
    headed = "--headed" in (argv or sys.argv[1:])
    creds = {"operator_id": "teller1", "password": "password"}
    jobs = {
        "balance": (
            "meridian_check_member_balance",
            {**creds, "member_number": "100234"},
        ),
        "missing": (
            "meridian_check_member_balance",
            {**creds, "member_number": "999999"},
        ),
        "hold": (
            "meridian_place_account_hold",
            {**creds, "member_number": "101555", "share_id": "101555-S0001-3", "reason": "FRAUD", "notes": "place hold"},
        ),
        "superhold": (
            "meridian_place_account_hold",
            {
                "operator_id": "super1",
                "password": "password",
                "operator_role": "supervisor",
                "member_number": "101555",
                "share_id": "101555-S0001-3",
                "reason": "LEGAL",
                "notes": "place hold",
            },
        ),
        "transfer": (
            "meridian_transfer_funds",
            {
                **creds,
                "member_number": "100987",
                "from_share": "100987-S0001",
                "to_share": "100987-MMKT-3",
                "amount": "1",
                "memo": "funds transfer",
            },
        ),
        "maintenance": (
            "meridian_check_member_balance",
            {**creds, "member_number": "100234", "inject": "maintenance"},
        ),
        "openshare": (
            "meridian_open_new_share",
            {**creds, "member_number": "102777", "share_type": "MMKT", "deposit": "5"},
        ),
        "lastname": (
            "meridian_member_inquiry",
            {**creds, "last_name": "Johnson"},
        ),
        "update": (
            "meridian_update_member_info",
            {
                **creds,
                "member_number": "103001",
                "email": "dorothy.vaughan+replay@example.com",
                "phone": "555-0133",
                "address": "58 Fortran Ave, Newport",
            },
        ),
        "bademail": (
            "meridian_update_member_info",
            {
                **creds,
                "member_number": "103001",
                "email": "not-an-email",
                "phone": "555-0133",
                "address": "58 Fortran Ave, Newport",
            },
        ),
        "server": (
            "meridian_check_member_balance",
            {**creds, "member_number": "100234", "inject": "server"},
        ),
    }
    if which not in jobs:
        print("usage: live_check [balance|missing|hold|superhold|transfer|openshare|lastname|update|bademail|maintenance|server]")
        return 2
    tool, args = jobs[which]
    result = invoke(tool, args, headed=headed)
    print(result.summary_line())
    print(result_as_tool_content(result))
    return 0 if result.ok or result.status.value == "escalated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
