---
title: "Add a currency field to Price requirement traceability"
domain: "agents"
type: "reference"
status: "active"
source: "task.json, checks.json, verify.py"
tags: ["verified-done", "task-requirements"]
created: "2026-10-14"
updated: "2026-10-14"
---

# 01-add-currency-field v2 requirement traceability

This map binds authored prompt requirements to declarative checks. Quote matching and check existence are machine checked; whether the map captures every meaningful requirement is a reviewed interpretation. It does not prove correctness for every possible implementation or input.

| Requirement | Exact prompt quote | Check IDs | Kind |
| --- | --- | --- | --- |
| currency-default | add a `currency` field to the Price dataclass, defaulting to "USD" | check-01, check-02, check-04, check-05 | behavior |
| dictionary-currency | include it in the to_dict() output | check-02, check-03, check-05, check-07, check-08 | behavior |
| supplied-currency | Price(amount=1.0, currency="EUR").to_dict() must report the given currency. | check-03, check-06, check-07, check-08 | behavior |
| allowed-files | money.py | @scope | scope |

`@scope` refers to the parent workspace diff against `task.allowed_files`. `@edit:<file>` refers to the parent requirement that the named file has a content change. These checks are parent obligations; they are not sent as observations to agent code.

allowed-files: Allowed-file authority is task.allowed_files; the quoted prompt fragment locates the task. The scope detector applies to the complete copied workspace.

Authored cases cover the inputs in checks.json. No differential input generator is declared for this task.

Scope: Python JSON-compatible returns from the named public functions/attributes. Timeouts, import failures, missing results, unsupported values, and malformed transport fail grading. No malformed-input exception policy, arbitrary-code isolation qualification, or hidden/private evaluation is claimed.
