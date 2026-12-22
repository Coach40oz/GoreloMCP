"""Integration checks over the FULL tool surface (all tool modules merged).

These pin the tool surface: the exact tool names per toolset,
the default exposure, destructive gating, MCP hints, LLM-facing metadata, and that every one of the
173 spec operations (2026-12-15 contract, 732a9fee8c84) is either declared by a tool, forbidden, or deliberately
excluded. The 2026-10-12 contract added the custom asset create, update and hardware types (declared by tools) and
GET /v1/api-keys and DELETE /v1/api-keys/{apiKeyId} (deliberately not exposed: no tool reaches /v1/api-keys at all).
The 2026-10-17 contract (a7954b24844b) added fourteen operations and every one has a tool: the twelve document operations
(the documents toolset, off by default), GET /v1/deletions (list_deletions) and GET /v1/assets/custom/{customAssetId}
(get_custom_asset, and the read-back of the two custom asset writes).
The 2026-10-29 contract (6c30770dffc0) added 44 operations: 42 have a tool (release 1.5.0) and two are deliberately
excluded (see EXCLUDED_OPS); NEW_OPS_OF_THE_2026_10_29_CONTRACT pins which tools declare each of the 44.
The 2026-11-05 contract (b0850edb962d) added one operation, GET /v1/tickets/sla/policies (list_sla_policies, release 1.6.0),
and more SLA fields on the ticket records (no new tool: get_ticket and list_tickets pass records through).
The 2026-12-15 contract (732a9fee8c84) added one operation, PATCH /v1/tickets/{ticketId}/comments/{commentId}
(update_ticket_comment, release 1.7.5), the one tool of that release.
The four operations that contract e15cb5a18ec2 added with a tool (GET /v1/alerts, POST /v1/invoices,
GET /v1/invoices/{invoiceId} and, forbidden, POST /v1/api-keys) are pinned one by one at the end of the coverage checks.
"""

from __future__ import annotations

import json

import pytest
from conftest import call_tool_raw, envelope, list_tools, pagination, paged_envelope

import tools  # noqa: F401  (registers every tool module)
from gorelo_client import FORBIDDEN_OPS, is_forbidden_op, is_side_effect_get
from settings import DEFAULT_TOOLSETS, TOOLSETS
import tools._common as common
from tools._common import REGISTRY

EXPECTED = {
    "core": {
        "regular": {
            "client_device_report", "health_check", "list_clients", "get_client", "create_client", "update_client",
            "list_client_locations", "list_contacts", "get_contact", "create_contact", "update_contact",
            "list_org_groups", "list_org_users", "list_agents", "get_agent", "list_custom_assets",
            "list_custom_asset_hardware_types", "create_custom_asset", "update_custom_asset",
            "post_alert", "list_alerts", "get_custom_asset", "list_deletions",
            # 1.4.0 (contract 05200951c89e, 125 operations): the per-agent reads, the asset types and the scripts
            "list_agent_apps", "get_agent_hardware", "list_agent_patches", "list_agent_available_updates",
            "list_agent_tags", "list_asset_types", "list_scripts", "get_script",
            # 1.5.0 (contract 6c30770dffc0, 169 operations): organization roles, group and user reads
            "list_org_roles", "get_org_group", "get_org_user",
            # 1.5.0: alerts, agents, policies, asset tags and asset types
            "get_alert", "set_alert_status", "update_agent", "list_policies", "get_policy", "list_asset_tags",
            "create_asset_type", "update_asset_type",
            # 1.5.0: client types, custom fields, locations, domains and contact tags
            "list_client_types", "list_client_custom_fields", "get_client_location", "create_client_location",
            "update_client_location", "create_client_domain", "update_client_domain", "list_contact_tags",
            # 1.7.0: the agent search (posture, offline days, operating system)
            "search_agents",
            # 1.7.3 (contract 533e6ec8e09e, 172 operations): the contact tag writes
            "create_contact_tag", "update_contact_tag",
        },
        "gated": {"delete_asset_type", "delete_client_location", "delete_client_domain", "delete_contact"},  # delete_contact: 1.5.2
    },
    "tickets": {
        "regular": {
            "list_tickets", "search_tickets", "get_ticket", "create_ticket", "update_ticket",
            "list_ticket_statuses", "list_ticket_types", "list_ticket_tags", "list_ticket_priorities",
            "list_ticket_sources", "list_ticket_comments", "get_ticket_comment", "create_ticket_comment",
            "list_ticket_conversations", "create_ticket_side_conversation", "create_ticket_approval",
            "get_ticket_approval", "upload_attachment",
            "update_ticket_approval",  # 1.5.0
            "list_sla_policies",  # 1.6.0 (contract b0850edb962d)
            "update_ticket_comment",  # 1.7.5 (contract 732a9fee8c84)
        },
        "gated": {"delete_ticket_comment"},
    },
    "time": {
        "regular": {
            "list_time_entries", "get_time_entry", "create_time_entry", "update_time_entry",
            "list_billing_roles", "list_work_types", "close_out_ticket", "list_tickets_without_time",
        },
        "gated": {"delete_time_entry"},
    },
    "billing": {
        "regular": {
            "list_contracts", "get_contract", "list_invoices", "get_invoice", "create_invoice",
            "export_invoice_pdf", "list_items", "get_item", "create_item", "update_item",
            "list_item_categories", "list_taxes",
            # 1.5.0: invoice update, payments (read only) and product charges
            "update_invoice", "list_payments", "get_payment", "list_product_charges", "get_product_charge",
            "create_product_charge", "update_product_charge",
        },
        "gated": {
            "delete_invoice", "delete_item", "create_approved_invoice",
            "approve_invoice", "delete_product_charge", "create_contract", "update_contract",  # 1.5.0
        },
    },
    "uptime": {
        "regular": {
            "list_uptime_checks", "get_uptime_check", "create_uptime_check", "update_uptime_check",
            "set_uptime_maintenance",
        },
        "gated": {"delete_uptime_check"},
    },
    "projects": {
        "regular": {
            "list_projects", "get_project", "create_project", "update_project", "list_project_tags",
            "list_project_types", "list_project_sections", "create_project_section",
            "update_project_section", "list_project_comments", "get_project_comment",
            "create_project_comment", "list_project_tasks", "get_project_task", "create_project_task",
            "update_project_task", "list_task_conversations", "create_task_side_conversation",
            "create_task_approval", "get_task_approval",
            "list_project_templates", "update_project_comment", "update_task_comment",  # 1.5.0
        },
        "gated": {"delete_project_task", "delete_project_comment"},
    },
    "forms": {
        "regular": {"list_forms", "list_form_responses", "create_form_submission_link"},
        "gated": set(),
    },
    "documents": {
        "regular": {
            "list_documents", "get_document", "export_document_pdf", "list_document_versions", "get_document_version",
            "list_document_related_items", "create_document", "update_document", "move_document", "archive_document",
            "restore_document", "unshare_document", "duplicate_document", "restore_document_version",
            "add_document_related_items",
            # 1.5.0: structured documents and their submissions (read only)
            "list_structured_documents", "get_structured_document", "list_structured_document_submissions",
            "get_structured_document_submission",
        },
        "gated": {"share_document", "remove_document_related_item"},
    },
}

# The tools that tools._common.HELD_TOOLS held back from 1.5.1 to 1.5.2 (Gorelo had not released contract writes). The set is empty
# again since 1.5.3; the tests of the mechanism put these two names into it with monkeypatch.
HELD_BEFORE_1_5_3 = frozenset({"create_contract", "update_contract"})

LEGACY_NAMES = {
    "create_ticket", "list_tickets", "search_tickets", "get_ticket", "list_ticket_statuses",
    "list_ticket_types", "list_ticket_tags", "list_ticket_priorities", "list_ticket_sources",
    "create_client", "update_client", "list_clients", "get_client", "list_client_locations",
    "create_contact", "update_contact", "list_contacts", "get_contact", "list_agents", "get_agent",
    "list_org_groups", "list_org_users", "post_alert", "health_check",
}

# Spec operations deliberately not exposed by any tool (besides FORBIDDEN_OPS): they cascade.
EXCLUDED_OPS = {
    "DELETE /v1/projects/{projectId}",
    "DELETE /v1/projects/{projectId}/sections/{sectionId}",
    # Added by the 2026-10-08 spec (98 operations). Money movement: no tool is built on them.
    "POST /v1/payments",
    "DELETE /v1/payments/{paymentId}",
    # Added by the 2026-10-12 spec (103 operations). API credentials: no tool reaches /v1/api-keys at all (the list
    # shows who holds keys, the DELETE revokes one, and POST /v1/api-keys, which mints one, is forbidden).
    "GET /v1/api-keys",
    "DELETE /v1/api-keys/{apiKeyId}",
    # Added by the 2026-10-29 spec (169 operations), left out on purpose:
    # the asset tag list is complete and unpaged, so the single-tag GET adds nothing the list does not show
    "GET /v1/assets/tags/{tagId}",
    # set_alert_status uses the bulk PATCH /v1/alerts, which covers one alert (it reports UpdatedIds), so the per-alert PATCH is a duplicate
    "PATCH /v1/alerts/{alertId}",
}

# The operations the 2026-10-12 contract added with a tool, and which tools declare each. Since the 2026-10-17
# contract the single custom asset GET is the read-back of both writes (the list was before): list_custom_assets is the only
# tool that declares the list.
CUSTOM_ASSET_OPS_AND_THEIR_TOOLS = {
    "GET /v1/assets/custom/hardware-types": {"list_custom_asset_hardware_types"},
    "POST /v1/assets/custom": {"create_custom_asset"},
    "PATCH /v1/assets/custom/{customAssetId}": {"update_custom_asset"},
    "GET /v1/assets/custom": {"list_custom_assets"},
    "GET /v1/assets/custom/{customAssetId}": {"get_custom_asset", "create_custom_asset", "update_custom_asset"},
}

# The operations contract e15cb5a18ec2 (2026-10-02) added, and which tools declare each: the alert list, the invoice
# create (a Draft by create_invoice, an Approved one by the gated create_approved_invoice) and the invoice read (which
# both create tools also use to read the new invoice back). POST /v1/api-keys is the fourth new operation: forbidden,
# so no tool may declare it.
NEW_OPS_AND_THEIR_TOOLS = {
    "GET /v1/alerts": {"list_alerts"},
    "POST /v1/invoices": {"create_invoice", "create_approved_invoice"},
    # 1.5.0: update_invoice and the gated approve_invoice read the invoice first (and update_invoice reads it back)
    # 1.7.5: delete_invoice(invoice_id=) reads the invoice first, to apply the same status check as the lookup by number
    "GET /v1/invoices/{invoiceId}": {
        "get_invoice", "create_invoice", "create_approved_invoice", "update_invoice", "approve_invoice", "delete_invoice",
    },
    "POST /v1/api-keys": set(),
}

# The twelve document operations the 2026-10-17 contract added, and which tools declare each. All of them are in the documents
# toolset. The documents themselves cannot be deleted through the API (there is no such operation); the only DELETE is the
# removal of a related-item link, declared by a gated tool, and the only gated tool that declares the PATCH is share_document.
DOCUMENT_OPS_AND_THEIR_TOOLS = {
    "GET /v1/documents": {"list_documents", "move_document"},
    "POST /v1/documents": {"create_document"},
    "GET /v1/documents/{documentId}": {"get_document", "update_document", "restore_document", "move_document"},
    "PATCH /v1/documents/{documentId}": {
        "update_document", "move_document", "archive_document", "restore_document", "unshare_document", "share_document",
    },
    "POST /v1/documents/{documentId}/duplicate": {"duplicate_document"},
    "GET /v1/documents/{documentId}/pdf": {"export_document_pdf"},
    "GET /v1/documents/{documentId}/related-items": {"add_document_related_items", "list_document_related_items"},
    "POST /v1/documents/{documentId}/related-items": {"add_document_related_items"},
    "DELETE /v1/documents/{documentId}/related-items/{relatedItemId}": {"remove_document_related_item"},
    "GET /v1/documents/{documentId}/versions": {"list_document_versions", "restore_document_version"},
    "GET /v1/documents/{documentId}/versions/{versionId}": {"get_document_version"},
    "POST /v1/documents/{documentId}/versions/{versionId}/restore": {"restore_document_version"},
}
# The thirteenth operation of that contract with a tool of its own (the fourteenth, the single custom asset GET, is pinned above).
DELETION_OPS_AND_THEIR_TOOLS = {"GET /v1/deletions": {"list_deletions"}}

# The 44 operations the 2026-10-29 contract (6c30770dffc0, release 1.5.0) added, and which tools declare each. An empty set
# is a deliberate exclusion (both are in EXCLUDED_OPS). A GET that is also the read-back of a write is declared by that write too.
# Payments are read only: GET /v1/payments and its single GET have tools, POST and DELETE /v1/payments stay excluded (2026-10-08).
NEW_OPS_OF_THE_2026_10_29_CONTRACT = {
    "PATCH /v1/alerts": {"set_alert_status"},
    "GET /v1/alerts/{alertId}": {"get_alert", "post_alert"},  # post_alert reads the new alert back (contract b20ea105cdf6, 1.7.5.1)
    "PATCH /v1/alerts/{alertId}": set(),  # deliberately excluded (EXCLUDED_OPS)
    "PATCH /v1/assets/agents/{agentAssetId}": {"update_agent"},
    "GET /v1/assets/policies": {"list_policies"},
    "GET /v1/assets/policies/{policyId}": {"get_policy"},
    "GET /v1/assets/tags": {"list_asset_tags"},
    "GET /v1/assets/tags/{tagId}": set(),  # deliberately excluded (EXCLUDED_OPS)
    "POST /v1/assets/types": {"create_asset_type"},
    "PATCH /v1/assets/types/{assetTypeId}": {"update_asset_type"},
    "DELETE /v1/assets/types/{assetTypeId}": {"delete_asset_type"},
    "GET /v1/clients/custom-fields": {"list_client_custom_fields"},
    "GET /v1/clients/types": {"list_client_types"},
    "POST /v1/clients/{clientId}/domains": {"create_client_domain"},
    "PATCH /v1/clients/{clientId}/domains/{domainId}": {"update_client_domain"},
    "DELETE /v1/clients/{clientId}/domains/{domainId}": {"delete_client_domain"},
    "POST /v1/clients/{clientId}/locations": {"create_client_location"},
    "GET /v1/clients/{clientId}/locations/{locationId}": {
        "create_client_location", "get_client_location", "update_client_location",
    },
    "PATCH /v1/clients/{clientId}/locations/{locationId}": {"update_client_location"},
    "DELETE /v1/clients/{clientId}/locations/{locationId}": {"delete_client_location"},
    "GET /v1/contacts/tags": {"list_contact_tags", "create_contact_tag", "update_contact_tag"},  # the two 1.7.3 writes read the list back
    "POST /v1/contracts": {"create_contract"},
    "PATCH /v1/contracts/{contractId}": {"update_contract"},
    "GET /v1/documents/structured": {"list_structured_documents"},
    "GET /v1/documents/structured/{structuredDocumentId}": {"get_structured_document"},
    "GET /v1/documents/structured/{structuredDocumentId}/submissions": {"list_structured_document_submissions"},
    "GET /v1/documents/structured/{structuredDocumentId}/submissions/{submissionId}": {"get_structured_document_submission"},
    "PATCH /v1/invoices/{invoiceId}": {"approve_invoice", "update_invoice"},
    "GET /v1/organization/groups/{groupId}": {"get_org_group"},
    "GET /v1/organization/roles": {"list_org_roles"},
    "GET /v1/organization/users/{userId}": {"get_org_user"},
    "GET /v1/payments": {"list_payments"},
    "GET /v1/payments/{paymentId}": {"get_payment"},
    "GET /v1/product-charges": {"list_product_charges"},
    "POST /v1/product-charges": {"create_product_charge"},
    "GET /v1/product-charges/{productChargeId}": {"create_product_charge", "get_product_charge"},
    "PATCH /v1/product-charges/{productChargeId}": {"update_product_charge"},
    "DELETE /v1/product-charges/{productChargeId}": {"delete_product_charge"},
    "GET /v1/projects/templates": {"list_project_templates"},
    "PATCH /v1/projects/{projectId}/comments/{commentId}": {"update_project_comment"},
    "PATCH /v1/projects/{projectId}/tasks/{taskId}/comments/{commentId}": {"update_task_comment"},
    "GET /v1/tickets/priorities": {"list_ticket_priorities"},
    "GET /v1/tickets/sources": {"list_ticket_sources"},
    "PATCH /v1/tickets/{ticketId}/approvals/{approvalId}": {"update_ticket_approval"},
}


DASHES = (chr(0x2014), chr(0x2013))


def _specs_by_name():
    return {s.name: s for s in REGISTRY.specs}


def test_registry_matches_the_configured_surface_exactly():
    declared = _specs_by_name()
    assert common.HELD_TOOLS == frozenset() and HELD_BEFORE_1_5_3 <= set(declared)
    specs = {name: spec for name, spec in declared.items() if not REGISTRY.is_held(name)}
    for toolset, groups in EXPECTED.items():
        got_regular = {n for n, s in specs.items() if s.toolset == toolset and s.kind != "destructive"}
        got_gated = {n for n, s in specs.items() if s.toolset == toolset and s.kind == "destructive"}
        assert got_regular == groups["regular"], (toolset, got_regular ^ groups["regular"])
        assert got_gated == groups["gated"], (toolset, got_gated ^ groups["gated"])
    assert len(specs) == 169  # 2.0.0 adds client_device_report (core), close_out_ticket and list_tickets_without_time (time): 166 before; 92 tools in 1.2.0; 1.3.0 added get_custom_asset, list_deletions and the 17 document tools; 1.4.0 eight reads; 1.5.0 41 tools (1.5.1 and 1.5.2 held two of them back; 1.5.3 released them); 1.5.2 adds delete_contact; 1.6.0 adds list_sla_policies; 1.7.0 adds search_agents; 1.7.3 adds create_contact_tag and update_contact_tag; 1.7.5 adds update_ticket_comment
    regular = {n for n, s in specs.items() if s.kind != "destructive"}
    assert (len(regular), len(specs) - len(regular)) == (151, 18)  # 148 regular before 2.0.0; (109, 10) until 1.5.0, which added 34 regular and 7 gated tools; 1.5.2 adds the gated delete_contact; 1.7.5 adds the regular update_ticket_comment (147 before)
    assert len(declared) == 169 and {declared[n].kind for n in HELD_BEFORE_1_5_3} == {"destructive"}  # every declared tool is registrable


def test_all_24_legacy_tool_names_still_exist():
    assert LEGACY_NAMES <= set(_specs_by_name())
    assert len(LEGACY_NAMES) == 24


# The two operations of the 2026-12-08 contract (533e6ec8e09e), both declared by the 1.7.3 tag tools.
NEW_OPS_OF_THE_2026_12_08_CONTRACT = {
    "POST /v1/contacts/tags": {"create_contact_tag"},
    "PATCH /v1/contacts/tags/{tagId}": {"update_contact_tag"},
}


def test_each_operation_the_2026_12_08_spec_added_is_declared_by_exactly_the_tools_meant_to_use_it(spec_index):
    for op, expected in NEW_OPS_OF_THE_2026_12_08_CONTRACT.items():
        assert op in spec_index.ops, op
        assert {s.name for s in REGISTRY.specs if op in s.ops} == expected, op
    # the two lists that became paged in the same contract are still declared by their one tool each
    assert {s.name for s in REGISTRY.specs if "GET /v1/assets/agents/{agentAssetId}/apps" in s.ops} == {"list_agent_apps"}
    assert {s.name for s in REGISTRY.specs if "GET /v1/assets/agents/{agentAssetId}/patches" in s.ops} == {"list_agent_patches"}


def test_the_operation_the_2026_12_15_spec_added_for_ticket_comments_is_declared_by_exactly_update_ticket_comment(spec_index):
    op = "PATCH /v1/tickets/{ticketId}/comments/{commentId}"
    assert op in spec_index.ops and not is_forbidden_op(op) and not is_side_effect_get(op)
    assert {s.name for s in REGISTRY.specs if op in s.ops} == {"update_ticket_comment"}
    spec = _specs_by_name()["update_ticket_comment"]
    assert (spec.toolset, spec.kind, spec.destructive_hint) == ("tickets", "write", True)


def test_every_spec_operation_is_covered_or_deliberately_excluded(spec_index):
    declared = {op for s in REGISTRY.specs for op in s.ops}
    # forbidden by SHAPE (placeholder names ignored): the spec's own keys must be exactly FORBIDDEN_OPS
    forbidden = {op for op in spec_index.ops if is_forbidden_op(op)}
    assert forbidden == set(FORBIDDEN_OPS) and "POST /v1/api-keys" in FORBIDDEN_OPS
    assert not {op for op in declared if is_forbidden_op(op)}
    assert not declared & EXCLUDED_OPS
    uncovered = set(spec_index.ops) - declared - forbidden - EXCLUDED_OPS
    assert uncovered == set(), sorted(uncovered)
    assert len(spec_index.ops) == 173
    # payments are recorded money: since 1.5.0 two tools READ them (list_payments, get_payment), but no tool declares a write
    # (POST /v1/payments, DELETE /v1/payments/{paymentId} stay excluded)
    assert not any("/v1/payments" in op and not op.startswith("GET ") for op in declared)


def test_each_operation_the_2026_10_02_spec_added_is_declared_by_exactly_the_tools_meant_to_use_it(spec_index):
    for op, expected in NEW_OPS_AND_THEIR_TOOLS.items():
        assert op in spec_index.ops, op
        users = {s.name for s in REGISTRY.specs if op in s.ops}
        assert users == expected, (op, users)
    # the api-keys create can mint credentials: forbidden by shape, declared by nobody, and no tool can be built on it
    assert is_forbidden_op("POST /v1/api-keys") and not NEW_OPS_AND_THEIR_TOOLS["POST /v1/api-keys"]
    assert not any(is_forbidden_op(op) for op in NEW_OPS_AND_THEIR_TOOLS if op != "POST /v1/api-keys")
    # the invoice create is the only POST on /v1/invoices and only the two create tools send it
    posters = {s.name for s in REGISTRY.specs if "POST /v1/invoices" in s.ops}
    assert {s.kind for s in REGISTRY.specs if s.name in posters} == {"write", "destructive"}
    assert {s.name for s in REGISTRY.specs if s.name in posters and s.kind == "destructive"} == {"create_approved_invoice"}


def test_each_operation_the_2026_10_12_spec_added_is_declared_by_exactly_the_tools_meant_to_use_it(spec_index):
    for op, expected in CUSTOM_ASSET_OPS_AND_THEIR_TOOLS.items():
        assert op in spec_index.ops, op
        assert {s.name for s in REGISTRY.specs if op in s.ops} == expected, op
    # the DELETE of a custom asset stays forbidden: no tool declares it
    assert not any(is_forbidden_op(op) for op in CUSTOM_ASSET_OPS_AND_THEIR_TOOLS)
    assert not any(is_forbidden_op(op) for s in REGISTRY.specs for op in s.ops)
    # the API key operations are deliberately not exposed: no tool declares anything under /v1/api-keys
    for op in ("GET /v1/api-keys", "DELETE /v1/api-keys/{apiKeyId}", "POST /v1/api-keys"):
        assert not [s.name for s in REGISTRY.specs if op in s.ops], op
    assert not [s.name for s in REGISTRY.specs if any("/v1/api-keys" in op for op in s.ops)]
    assert not any("/v1/api-keys" in op for op in {op for s in REGISTRY.specs for op in s.ops})
    # creating and updating write; neither can delete
    kinds = {s.name: (s.kind, s.destructive_hint) for s in REGISTRY.specs}
    assert kinds["create_custom_asset"] == ("write", False) and kinds["update_custom_asset"] == ("write", True)
    assert kinds["list_custom_asset_hardware_types"][0] == "read"


def test_the_operation_the_2026_11_05_spec_added_is_declared_by_exactly_list_sla_policies(spec_index):
    op = "GET /v1/tickets/sla/policies"
    assert op in spec_index.ops and not is_forbidden_op(op) and not is_side_effect_get(op)
    assert op not in EXCLUDED_OPS
    assert {s.name for s in REGISTRY.specs if op in s.ops} == {"list_sla_policies"}
    spec = _specs_by_name()["list_sla_policies"]
    assert (spec.toolset, spec.kind, spec.ops) == ("tickets", "read", [op])
    assert "tickets" in DEFAULT_TOOLSETS  # the new read is in the default tool list


def test_each_operation_the_2026_10_29_spec_added_is_declared_by_exactly_the_tools_meant_to_use_it(spec_index):
    assert len(NEW_OPS_OF_THE_2026_10_29_CONTRACT) == 44
    for op, expected in NEW_OPS_OF_THE_2026_10_29_CONTRACT.items():
        assert op in spec_index.ops, op
        users = {s.name for s in REGISTRY.specs if op in s.ops}
        assert users == expected, (op, users)
    # an operation without a tool is exactly one of the deliberate exclusions, and every exclusion of this contract is listed here
    uncovered = {op for op, tools_ in NEW_OPS_OF_THE_2026_10_29_CONTRACT.items() if not tools_}
    assert uncovered == {"GET /v1/assets/tags/{tagId}", "PATCH /v1/alerts/{alertId}"} and uncovered <= EXCLUDED_OPS
    assert not any(is_forbidden_op(op) for op in NEW_OPS_OF_THE_2026_10_29_CONTRACT)
    specs = _specs_by_name()
    for op, names in NEW_OPS_OF_THE_2026_10_29_CONTRACT.items():
        method = op.split(" ", 1)[0]
        for name in names:
            # a GET is declared by reads and by the writes that read their record back, never by a tool of the wrong kind
            if method == "GET" and specs[name].kind == "read":
                continue
            assert specs[name].kind != "read", (op, name)
    # the gated tools of the contract: the three deletes of asset types, locations and domains and of product charges, the invoice
    # approval and the two contract writes (a contract bills the client from its start date on)
    gated = {name for names in NEW_OPS_OF_THE_2026_10_29_CONTRACT.values() for name in names if specs[name].kind == "destructive"}
    assert gated == {
        "delete_asset_type", "delete_client_location", "delete_client_domain", "delete_product_charge",
        "approve_invoice", "create_contract", "update_contract",
    }
    # no DELETE of a client, contact, ticket, agent, custom asset or contract exists among them, and no tool reaches a payment write
    assert not [op for op in NEW_OPS_OF_THE_2026_10_29_CONTRACT if op.startswith("DELETE /v1/contracts")]
    assert {op for op, names in NEW_OPS_OF_THE_2026_10_29_CONTRACT.items() if "/v1/payments" in op and names} == {
        "GET /v1/payments", "GET /v1/payments/{paymentId}",
    }


@pytest.mark.anyio
async def test_default_toolsets_expose_106_tools_and_no_gated_ones(server_factory):
    server = server_factory(toolsets=frozenset(DEFAULT_TOOLSETS), destructive=False)
    names = {t.name for t in await list_tools(server)}
    expected = set().union(*(EXPECTED[ts]["regular"] for ts in DEFAULT_TOOLSETS))
    assert names == expected
    assert len(names) == 106  # 103 until 2.0.0 added client_device_report, close_out_ticket and list_tickets_without_time; 102 until 1.7.5 added update_ticket_comment; 100 until 1.7.3 added create_contact_tag and update_contact_tag; 99 until 1.7.0 added search_agents; 98 until 1.6.0 added list_sla_policies; 71 until 1.5.0 added 27 default-toolset tools; 63 until 1.4.0 added eight core reads; 58 until the 2026-10-12 contract added the three custom asset tools, 61 until the 2026-10-17 one added get_custom_asset and list_deletions
    assert {"list_alerts", "get_invoice", "create_invoice", "get_custom_asset", "list_deletions"} <= names
    assert "create_approved_invoice" not in names  # it needs GORELO_ENABLE_DESTRUCTIVE as well
    assert not any("document" in name for name in names)  # the documents toolset is off by default


@pytest.mark.anyio
async def test_default_toolsets_with_the_flag_expose_120_tools(server_factory):
    # the with-flag twin of the test above: the same five toolsets plus their gated tools (14 of the 18)
    server = server_factory(toolsets=frozenset(DEFAULT_TOOLSETS), destructive=True)
    names = {t.name for t in await list_tools(server)}
    regular = set().union(*(EXPECTED[ts]["regular"] for ts in DEFAULT_TOOLSETS))
    gated = set().union(*(EXPECTED[ts]["gated"] for ts in DEFAULT_TOOLSETS))
    assert names == regular | gated
    assert (len(regular), len(gated), len(names)) == (106, 14, 120)
    assert {"create_approved_invoice", "delete_invoice"} <= names


def test_documents_is_the_last_toolset_and_the_default_leaves_it_off():
    assert TOOLSETS[-1] == "documents" and "documents" not in DEFAULT_TOOLSETS
    assert TOOLSETS == (*DEFAULT_TOOLSETS, "projects", "forms", "documents")


def test_each_operation_the_2026_10_17_spec_added_is_declared_by_exactly_the_tools_meant_to_use_it(spec_index):
    added = {**DOCUMENT_OPS_AND_THEIR_TOOLS, **DELETION_OPS_AND_THEIR_TOOLS}
    assert len(DOCUMENT_OPS_AND_THEIR_TOOLS) == 12
    for op, expected in added.items():
        assert op in spec_index.ops, op
        assert {s.name for s in REGISTRY.specs if op in s.ops} == expected, op
    # the table holds every operation under /v1/documents, so the toolset covers the whole surface and no document can be deleted
    # (the structured documents of the 2026-10-29 contract, /v1/documents/structured, are read only and pinned in NEW_OPS_OF_THE_2026_10_29_CONTRACT)
    assert {op for op in spec_index.ops if "/v1/documents" in op and "/v1/documents/structured" not in op} == set(
        DOCUMENT_OPS_AND_THEIR_TOOLS
    )
    specs = _specs_by_name()
    assert {specs[name].toolset for names in DOCUMENT_OPS_AND_THEIR_TOOLS.values() for name in names} == {"documents"}
    delete_op = "DELETE /v1/documents/{documentId}/related-items/{relatedItemId}"
    assert {specs[name].kind for name in DOCUMENT_OPS_AND_THEIR_TOOLS[delete_op]} == {"destructive"}
    patch_op = "PATCH /v1/documents/{documentId}"
    assert {name for name in DOCUMENT_OPS_AND_THEIR_TOOLS[patch_op] if specs[name].kind == "destructive"} == {"share_document"}
    # the spec names no export event for the document PDF: it is a plain read, not a side-effect GET like the invoice PDF
    assert not is_side_effect_get("GET /v1/documents/{documentId}/pdf") and specs["export_document_pdf"].kind == "read"
    assert specs["list_deletions"].toolset == "core" and specs["list_deletions"].kind == "read"
    assert not any(is_forbidden_op(op) for op in added)


@pytest.mark.anyio
async def test_held_tools_are_registered_under_no_setting(server_factory, monkeypatch):
    """The mechanism of tools._common.HELD_TOOLS: with the two contract writes put into the set, no setting registers them."""
    monkeypatch.setattr(common, "HELD_TOOLS", HELD_BEFORE_1_5_3)
    held = HELD_BEFORE_1_5_3
    everything = frozenset(TOOLSETS)
    for destructive_tools in (None, frozenset(held), frozenset({*held, "delete_invoice"})):
        for toolsets in (everything, frozenset({"billing"})):
            names = {t.name for t in await list_tools(server_factory(toolsets=toolsets, destructive=True, destructive_tools=destructive_tools))}
            assert not names & held, (toolsets, destructive_tools)
            assert {"list_contracts", "get_contract"} <= names  # the reads stay
    assert not {t.name for t in await list_tools(server_factory(toolsets=everything, destructive=False))} & held
    # only the view that tests use registers them
    names = {t.name for t in await list_tools(server_factory(registry=REGISTRY.with_held(), toolsets=everything, destructive=True))}
    assert held <= names and len(names) == 169


@pytest.mark.anyio
async def test_nothing_is_held_back_and_the_flag_registers_every_declared_tool(server_factory):
    assert common.HELD_TOOLS == frozenset()
    everything = frozenset(TOOLSETS)
    on = {t.name for t in await list_tools(server_factory(toolsets=everything, destructive=True))}
    assert on == {spec.name for spec in REGISTRY.specs} and len(on) == 169
    # a list of gated names registers exactly them, the two contract writes included
    one = {t.name for t in await list_tools(server_factory(toolsets=frozenset({"billing"}), destructive=True, destructive_tools=frozenset(HELD_BEFORE_1_5_3)))}
    assert HELD_BEFORE_1_5_3 <= one and "delete_invoice" not in one


@pytest.mark.anyio
async def test_destructive_flag_adds_exactly_the_gated_tools(server_factory):
    off = {t.name for t in await list_tools(server_factory(toolsets=frozenset(TOOLSETS), destructive=False))}
    on = {t.name for t in await list_tools(server_factory(toolsets=frozenset(TOOLSETS), destructive=True))}
    gated = set().union(*(EXPECTED[ts]["gated"] for ts in TOOLSETS))
    assert on - off == gated
    assert not off & gated


@pytest.mark.anyio
async def test_hints_follow_the_tool_kind(server_factory):
    specs = _specs_by_name()
    for tool in await list_tools(server_factory(toolsets=frozenset(TOOLSETS), destructive=True)):
        spec = specs[tool.name]
        ann = tool.annotations
        if spec.kind == "read":
            assert ann.readOnlyHint is True and ann.destructiveHint is False, tool.name
        elif spec.kind == "destructive":
            assert ann.destructiveHint is True and ann.readOnlyHint is False, tool.name
        else:
            assert ann.readOnlyHint is False, tool.name
            if tool.name.startswith(("update_", "set_")):
                assert ann.destructiveHint is True, f"{tool.name} overwrites data: destructive_hint=True"
            if tool.name.startswith("create_"):
                assert ann.destructiveHint is False, tool.name


@pytest.mark.anyio
async def test_every_tool_and_param_is_described_without_dashes(server_factory):
    for tool in await list_tools(server_factory(toolsets=frozenset(TOOLSETS), destructive=True)):
        assert tool.description and len(tool.description) > 40, tool.name
        assert not any(d in tool.description for d in DASHES), tool.name
        for pname, prop in (tool.inputSchema.get("properties") or {}).items():
            desc = prop.get("description")
            assert desc, f"{tool.name}.{pname} has no description"
            assert not any(d in desc for d in DASHES), f"{tool.name}.{pname}"
            assert pname == pname.lower(), f"{tool.name}.{pname} is not snake_case"


@pytest.mark.anyio
async def test_destructive_tools_require_confirm_defaulting_to_false(server_factory):
    specs = _specs_by_name()
    for tool in await list_tools(server_factory(toolsets=frozenset(TOOLSETS), destructive=True)):
        if specs[tool.name].kind == "destructive":
            confirm = tool.inputSchema["properties"]["confirm"]
            assert confirm.get("default") is False, tool.name


@pytest.mark.anyio
async def test_default_tools_list_stays_within_budget(server_factory):
    tools_list = await list_tools(server_factory(toolsets=frozenset(DEFAULT_TOOLSETS), destructive=False))
    size = len(json.dumps([t.model_dump(mode="json", exclude_none=True) for t in tools_list]))
    # The budget sits about 1 percent above the size measured for the current release (see the constant below). It
    # was raised once for the three default tools contract e15cb5a18ec2 added, once more for the custom properties of
    # contract 1b1c0cec0e9a and twice for release 1.3.0; growth beyond it needs a deliberate bump, because every byte here is
    # context claude.ai loads in every conversation that uses the connector.
    assert size < TOOLS_LIST_BUDGET_BYTES, size


# For 2.0.0 the default tools/list measures 174_801 bytes (106 tools). With every toolset and the gated tools on (169 tools) it
# measures 289_543 bytes. The budget below (175_300) leaves 499 bytes. The derived tool titles are gone
# (server.omit_default_title, about 3_800 bytes less), and client_device_report, close_out_ticket, list_tickets_without_time and the
# larger get_ticket text are in.
# On fastmcp 4.2.10 (an upgrade test) the same 103 tools measure 170_041 bytes, 3_800 more with no tool change: FastMCP 4 puts a
# `title` on every tool (derived from the name, for example "Post Alert") and the list measures about 2_000 bytes of those titles
# plus their keys. The budget was moved by the same 1 percent margin (171_800) for that test; whether to drop the titles instead
# (a transform in server.py) is a decision for the real upgrade (the titles were dropped in 2.0.0).
# For 1.7.5 the default tools/list measures 166_219 bytes (103 tools): update_ticket_comment, send_email on create_ticket_comment and
# update_ticket, idempotency_key on create_ticket, display_number on create_invoice and update_invoice and the sentences that go with
# them (delete_invoice and create_approved_invoice are gated and not in the default list; 165_966 on the merged tree, 166_124 after
# the first fix round, which rewrote the texts of create_ticket, the invoice tools and the refusal of update_ticket_comment, and
# 166_219 after the second). The budget was set to the 166_124 of the first fix round plus about 1 percent, rounded up to the next
# 100 (167_800); 166_219 is still below it, so it stays.
# For 1.7.3 the default tools/list measured 160_916 bytes (102 tools): the two contact tag writes (about 3_200 bytes), the Query, PageSize
# and Cursor parameters and texts of list_agent_apps and list_agent_patches (about 1_500), and the sentences of list_contact_tags, update_ticket
# and the product charge tools. The budget is that plus about 1 percent, rounded up to the next 100 (162_600).
# For 1.7.0 the default tools/list measured 155_209 bytes (100 tools; 149_321 at 1.6.0): the new search_agents read, the ticket reference sentences on
# the tools that take one ticket_id (a GUID, a number or a display number), the new search_tickets filters, the `view` parameter of
# the list tools and auto_service_line on create_time_entry (the documents toolset, with the edits of update_document, is not in the
# default list). The budget is that plus about 1 percent, rounded up to the next 100 (156_800).
# For 1.6.0 the default tools/list measured 149_321 bytes after the merge of the six packages (148_554 at P0): the angle-bracket sentence on the
# four comment body parameters, the strict bounds of actual_hours and distance, and the texts of the other packages. The budget is that plus
# about 1 percent, rounded up to the next 100 (150_900).
# Earlier, for P0 alone, the default tools/list measured 148_554 bytes (99 tools; the 98 tools of 1.5.3 left 22 bytes under the old 147_200 budget): the new
# list_sla_policies read, the Sla sentences of get_ticket and list_tickets and the HTML text of create_ticket's description. The budget
# is that plus about 1 percent, rounded up to the next 100.
# For 1.5.0 the default tools/list measured 145_706 bytes (it held 71 tools; release 1.5.0 added 27 to the default toolsets: the
# organization, alert, agent, policy, asset type, client, location, domain, contact tag, billing, payment, product charge and
# ticket tools, and the new parameters and texts of the changed ones). The budget is that plus about 1 percent, rounded up to the next 100.
# For 1.4.2 the default tools/list measured 104_764 bytes (the budget below is unchanged): the update_contact texts about the
# secondary emails and the region code note grew by 64 bytes.
# For 1.4.0 the default tools/list measured 104_409 bytes: the eight new core tools (6_301 bytes) and the new 1.4.0 parameters of
# list_clients, update_client, list_alerts, post_alert, list_tickets and the custom asset tools. The budget is that plus about 1 percent,
# rounded up to the next 100.
# The default tools/list measured 95425 bytes for 1.3.0 (90209 for 1.2.0; the documents toolset and the gated tools are not in
# it): the deletions and custom asset tools, the strict status texts, the upload_attachment text, health_check's api_host and
# gated_tools; the budget is that plus about 1 percent. The budget leaves 975 bytes above that: the size plus 1 percent, rounded
# up to the next 100.
# At 1.2.0 the default tools/list was 90_209 bytes with all the texts of the custom properties (gated tools such as the delete
# tools and create_approved_invoice are not in it). Before them it was 89_083 bytes. They add 842 bytes for update_client,
# which gained custom_properties and clear_custom_property_ids (an object entry {id, value} and a list of ids, with their
# texts), and for the get_client and list_clients texts about CustomProperties (contract 1b1c0cec0e9a), 73 bytes for the
# same contract's sentence on the two device tools, 108 bytes for the update_client sentence that has the model compare
# the returned Values with what it sent, and 103 bytes for the one that says update_client reads the client first. At 1.2.0
# the budget left 891 bytes (about 1 percent) above that.
TOOLS_LIST_BUDGET_BYTES = 175_300
MAX_TOOL_DESCRIPTION_CHARS = 900
MAX_PARAM_DESCRIPTION_CHARS = 220


@pytest.mark.anyio
async def test_a_list_answer_names_has_more_and_truncated_before_its_rows(server_factory, mock_gorelo):
    # Claude Code keeps only the first 2 KB of an answer above about 50 KB (the rest goes to a file), so the counts and flags of a
    # paged list (has_more) and of an auto-paged scan (truncated) stand before "items" in the text a client receives, and the
    # rows are the last key. list_agent_apps names its rows "Items" and puts has_more and next_cursor of a page before them too.
    ticket_rows = [{"Id": f"00000000-0000-4000-8000-{n:012d}", "Number": n, "Title": "x" * 300} for n in range(1, 41)]
    app_rows = [{"Name": f"App {n}", "Version": "1.0", "Publisher": "z" * 300} for n in range(1, 41)]
    agent = "00000000-0000-4000-8000-0000000000a7"
    mock_gorelo.on("GET", "/v1/clients", paged_envelope([{"Id": n, "Name": f"Client {n}", "Notes": "y" * 300} for n in range(1, 41)], next_cursor="40", total_count=90))
    mock_gorelo.on("GET", "/v1/tickets", paged_envelope(ticket_rows))
    mock_gorelo.on(
        "GET", f"/v1/assets/agents/{agent}/apps",
        envelope({"LastScannedOn": "2026-12-08T08:00:00Z", "Items": app_rows}, pagination("40", 90)),
    )
    server = server_factory()
    for tool, args, flags, last in (
        ("list_clients", {}, ("count", "total_count", "has_more", "next_cursor", "filters"), "items"),
        ("search_tickets", {}, ("count", "total_count", "truncated", "complete_scan", "filters"), "items"),
        ("list_agent_apps", {"agent_id": agent, "page_size": 40}, ("LastScannedOn", "total_count", "has_more", "next_cursor"), "Items"),
    ):
        raw = await call_tool_raw(server, tool, args)
        assert not raw.is_error, tool
        text = raw.content[0].text
        assert list(json.loads(text))[-1] == last, tool  # nothing follows the rows
        for key in flags:
            assert text.index(f'"{key}"') < text.index(f'"{last}"'), (tool, key)
        assert len(text) > 10_000  # a long answer
        assert text.index(f'"{flags[2]}"') < 2000, tool  # inside the first 2 KB that a client keeps when it cuts the rest off


@pytest.mark.anyio
async def test_search_tickets_and_search_agents_keep_items_last_with_a_note_through_a_real_client(server_factory, mock_gorelo):
    # The scan flags (truncated, matched, scanned, stopped_early) and the note are added after the shared result is built: items must
    # still be the last key, so a client that keeps only the first 2 KB of a long answer sees them.
    tickets = [{"Id": f"00000000-0000-4000-8000-{n:012d}", "Number": n, "Title": "x" * 300} for n in range(1, 41)]
    agents = [{"Id": f"00000000-0000-4000-8000-{n:012d}", "Name": f"PC{n}", "Notes": "y" * 300, "Os": "Windows 11"} for n in range(1, 41)]
    mock_gorelo.on("GET", "/v1/tickets", paged_envelope(tickets))
    mock_gorelo.on("GET", "/v1/assets/agents", paged_envelope(agents))
    server = server_factory()
    for tool, args in (("search_tickets", {"limit": 5}), ("search_agents", {"os": "windows", "limit": 5})):
        raw = await call_tool_raw(server, tool, args)
        assert not raw.is_error, tool
        text = raw.content[0].text
        body = json.loads(text)
        assert "note" in body and list(body)[-1] == "items", tool
        for key in ("truncated", "matched", "scanned", "note"):
            assert text.index(f'"{key}"') < text.index('"items"'), (tool, key)


@pytest.mark.anyio
async def test_every_description_stays_within_the_caps(server_factory):
    for tool in await list_tools(server_factory(toolsets=frozenset(TOOLSETS), destructive=True)):
        assert len(tool.description or "") <= MAX_TOOL_DESCRIPTION_CHARS, (tool.name, len(tool.description))
        for pname, prop in (tool.inputSchema.get("properties") or {}).items():
            assert len(prop.get("description", "")) <= MAX_PARAM_DESCRIPTION_CHARS, (tool.name, pname)
