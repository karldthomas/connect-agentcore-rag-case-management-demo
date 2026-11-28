"""CloudFormation custom-resource handlers for Connect/Cases associations.

Native CloudFormation resources own the Connect flow, Cases domain, fields,
layouts, templates, and security profiles.  Two service operations are not
represented as properties in those resource schemas:

* associating a phone number with a contact flow;
* configuring Cases template tag propagation.

This module keeps those operations inside the CloudFormation lifecycle.  It is
not an independent deployment path and is deliberately idempotent.
"""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Any

import boto3

LOGGER = logging.getLogger(__name__)
LOGGER.setLevel(logging.INFO)


def _client(service: str) -> Any:
    return boto3.client(service)


def _send_response(event: dict[str, Any], context: Any, status: str, data: dict[str, Any], reason: str = "") -> None:
    response_url = event.get("ResponseURL")
    if not response_url:
        return
    response_body = {
        "Status": status,
        "Reason": reason or f"See CloudWatch Log Stream: {getattr(context, 'log_stream_name', 'local')}",
        "PhysicalResourceId": event.get("PhysicalResourceId") or event.get("LogicalResourceId", "HorizonCustomResource"),
        "StackId": event.get("StackId", "local"),
        "RequestId": event.get("RequestId", "local"),
        "LogicalResourceId": event.get("LogicalResourceId", "local"),
        "Data": data,
    }
    payload = json.dumps(response_body).encode("utf-8")
    request = urllib.request.Request(
        response_url,
        data=payload,
        headers={"content-type": "", "content-length": str(len(payload))},
        method="PUT",
    )
    with urllib.request.urlopen(request, timeout=10):
        pass


def _associate_phone_flow(properties: dict[str, Any], connect_client: Any) -> dict[str, str]:
    phone_number_id = str(properties["PhoneNumberId"])
    instance_id = str(properties["InstanceId"])
    contact_flow_id = str(properties["ContactFlowId"])
    connect_client.associate_phone_number_contact_flow(
        PhoneNumberId=phone_number_id,
        InstanceId=instance_id,
        ContactFlowId=contact_flow_id,
    )
    return {
        "InstanceId": instance_id,
        "PhoneNumberId": phone_number_id,
        "ContactFlowId": contact_flow_id,
    }


def _disassociate_phone_flow(properties: dict[str, Any], connect_client: Any) -> dict[str, str]:
    phone_number_id = str(properties["PhoneNumberId"])
    instance_id = str(properties["InstanceId"])
    try:
        connect_client.disassociate_phone_number_contact_flow(
            PhoneNumberId=phone_number_id,
            InstanceId=instance_id,
        )
    except connect_client.exceptions.ResourceNotFoundException:
        LOGGER.info("phone-flow association already absent: %s/%s", instance_id, phone_number_id)
    return {"InstanceId": instance_id, "PhoneNumberId": phone_number_id}


def _propagate_case_template_tags(properties: dict[str, Any], cases_client: Any) -> dict[str, str]:
    domain_id = str(properties["DomainId"])
    template_id = str(properties["TemplateId"])
    resource_type = str(properties.get("ResourceType", "Cases"))
    tag_key = str(properties["TagKey"])
    tag_value = str(properties["TagValue"])

    current = cases_client.get_template(domainId=domain_id, templateId=template_id)
    update: dict[str, Any] = {
        "domainId": domain_id,
        "templateId": template_id,
        "tagPropagationConfigurations": [
            {"resourceType": resource_type, "tagMap": {tag_key: tag_value}}
        ],
    }
    for source, target in (
        ("name", "name"),
        ("description", "description"),
        ("layoutConfiguration", "layoutConfiguration"),
        ("requiredFields", "requiredFields"),
        ("status", "status"),
        ("rules", "rules"),
    ):
        if source in current and current[source] is not None:
            update[target] = current[source]
    cases_client.update_template(**update)
    return {"DomainId": domain_id, "TemplateId": template_id, "TagKey": tag_key, "TagValue": tag_value}


def _handle(event: dict[str, Any], context: Any, *, connect_client: Any, cases_client: Any) -> dict[str, Any]:
    request_type = str(event.get("RequestType", "Create"))
    properties = dict(event.get("ResourceProperties") or {})
    action = str(properties.get("Action", ""))
    if action == "AssociatePhoneFlow":
        physical_id = f"phone-flow:{properties['InstanceId']}:{properties['PhoneNumberId']}"
        if request_type == "Delete":
            data = _disassociate_phone_flow(properties, connect_client)
        else:
            data = _associate_phone_flow(properties, connect_client)
    elif action == "PropagateCaseTemplateTags":
        physical_id = f"case-template-tags:{properties['DomainId']}:{properties['TemplateId']}"
        data = {} if request_type == "Delete" else _propagate_case_template_tags(properties, cases_client)
    else:
        raise ValueError(f"unsupported custom-resource action: {action!r}")
    return {"PhysicalResourceId": physical_id, "Data": data}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Handle a CloudFormation custom-resource event."""

    try:
        result = _handle(event, context, connect_client=_client("connect"), cases_client=_client("connectcases"))
        _send_response(event, context, "SUCCESS", result["Data"])
        return result
    except Exception as exc:  # pragma: no cover - exercised by CloudFormation, not unit tests
        LOGGER.exception("CloudFormation custom resource failed")
        _send_response(event, context, "FAILED", {}, str(exc))
        raise

