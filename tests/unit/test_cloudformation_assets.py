from __future__ import annotations

import json
from pathlib import Path

import yaml

from infrastructure.custom_resources.connect_cases import _handle


ROOT = Path(__file__).resolve().parents[2]


class CloudFormationLoader(yaml.SafeLoader):
    """Parse intrinsic functions as opaque values for structural assertions."""


def _intrinsic(loader: yaml.Loader, node: yaml.Node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


for _tag in (
    "!Ref",
    "!Sub",
    "!GetAtt",
    "!Select",
    "!Split",
    "!If",
    "!Equals",
    "!Not",
    "!And",
    "!Or",
    "!Condition",
):
    CloudFormationLoader.add_constructor(_tag, _intrinsic)


def test_horizon_flow_asset_is_valid_connect_flow() -> None:
    payload = json.loads((ROOT / "connect" / "flows" / "horizon-inbound.json").read_text())
    assert payload["Version"] == "2019-10-30"
    assert payload["StartAction"] in {action["Identifier"] for action in payload["Actions"]}
    assert {action["Type"] for action in payload["Actions"]} >= {
        "MessageParticipant",
        "ConnectParticipantWithLexBot",
        "DisconnectParticipant",
        "UpdateContactRecordingAndAnalyticsBehavior",
    }
    assert payload["StartAction"] == "horizon-recording-analytics"
    recording = next(action for action in payload["Actions"] if action["Identifier"] == "horizon-recording-analytics")
    assert recording["Parameters"]["VoiceBehavior"]["VoiceRecordingBehavior"] == {
        "RecordedParticipants": ["Agent", "Customer"],
        "IVRRecordingBehavior": "Enabled",
    }
    assert recording["Parameters"]["VoiceBehavior"]["VoiceAnalyticsBehavior"] == {
        "Enabled": "True",
        "AnalyticsLanguage": "en-US",
        "AnalyticsModes": ["PostContact", "AutomatedInteraction"],
        "ConversationalAnalyticsRedactionConfiguration": {
            "Enabled": "True",
            "RedactionResults": "RedactedOnly",
            "RedactionMaskMode": "PII",
        },
    }
    lex_action = next(action for action in payload["Actions"] if action["Type"] == "ConnectParticipantWithLexBot")
    assert lex_action["Parameters"]["LexSessionAttributes"]["phoneNumber"] == "$.CustomerEndpoint.Address"
    q_session = next(action for action in payload["Actions"] if action["Identifier"] == "horizon-create-q-session")
    assert q_session["Type"] == "CreateWisdomSession"
    q_return = next(action for action in payload["Actions"] if action["Identifier"] == "horizon-q-return")
    assert q_return["Parameters"]["ComparisonValue"] == "$.Lex.SessionAttributes.Tool"
    q_return_operands = {
        condition["Condition"]["Operands"][0]
        for condition in q_return["Transitions"]["Conditions"]
    }
    assert {"CreateMaintenanceCase", "CREATE_MAINTENANCE_CASE"} <= q_return_operands
    case_create = next(action for action in payload["Actions"] if action["Identifier"] == "horizon-case-create")
    assert case_create["Type"] == "InvokeLambdaFunction"
    assert case_create["Parameters"]["LambdaInvocationAttributes"]["caseAction"] == "create"
    assert case_create["Parameters"]["LambdaInvocationAttributes"]["caseDescription"] == (
        "$.Lex.SessionAttributes.caseDescription"
    )
    case_result = next(action for action in payload["Actions"] if action["Identifier"] == "horizon-case-result")
    assert case_result["Parameters"]["ComparisonValue"] == "$.External.caseCreated"
    assert any(action["Type"] == "InvokeLambdaFunction" for action in payload["Actions"])
    assert not any(action["Identifier"] == "horizon-select-conversation-mode" for action in payload["Actions"])
    nova_voice = next(
        action for action in payload["Actions"] if action["Identifier"] == "horizon-nova-sonic-voice"
    )
    assert nova_voice["Type"] == "UpdateContactTextToSpeechVoice"
    assert nova_voice["Parameters"] == {
        "TextToSpeechVoice": "Matthew",
        "TextToSpeechEngine": "generative",
        "TextToSpeechStyle": "None",
    }
    assert any(action["Type"] == "TransferContactToQueue" for action in payload["Actions"])


def test_connect_cases_stack_declares_native_resources() -> None:
    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/06-connect-config.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    resource_types = {resource["Type"] for resource in template["Resources"].values()}
    assert "AWS::Cases::Domain" in resource_types
    assert "AWS::Cases::Field" in resource_types
    assert "AWS::Cases::Layout" in resource_types
    assert "AWS::Cases::Template" in resource_types
    assert "AWS::CustomerProfiles::Domain" in resource_types
    assert "AWS::Connect::ContactFlow" in resource_types
    assert "AWS::Connect::IntegrationAssociation" in resource_types
    assert "AWS::Connect::SecurityProfile" in resource_types
    assert "AWS::Lex::Bot" in resource_types
    assert "AWS::Lex::BotVersion" in resource_types
    assert "AWS::Lex::BotAlias" in resource_types
    for resource_name in (
        "HorizonWorkOrderStatus",
        "HorizonScheduledFor",
        "HorizonTechnician",
        "HorizonCallbackPhone",
    ):
        assert template["Resources"][resource_name]["Type"] == "AWS::Cases::Field"
    layout = template["Resources"]["HorizonCaseLayout"]["Properties"]["Content"]["Basic"]
    layout_field_ids = [
        field["Id"]
        for panel in (layout["TopPanel"], layout["MoreInfo"])
        for section in panel["Sections"]
        for field in section["FieldGroup"]["Fields"]
    ]
    assert len(layout_field_ids) == len({str(field_id) for field_id in layout_field_ids})
    assert template["Resources"]["HorizonVoiceAgentFunction"]["Properties"]["Handler"] == "integrations.voice_agent.handler"
    voice_policies = template["Resources"]["HorizonVoiceAgentFunction"]["Properties"]["Policies"]
    voice_statements = [
        statement
        for policy in voice_policies
        if isinstance(policy, dict) and "Statement" in policy
        for statement in policy["Statement"]
    ]
    assert any(
        statement.get("Action") == "connect:DescribeContact"
        and "contact/*" in str(statement.get("Resource"))
        for statement in voice_statements
    )
    assert template["Resources"]["HorizonVoiceAgentLambdaIntegration"]["Properties"]["IntegrationType"] == "LAMBDA_FUNCTION"
    assert template["Resources"]["HorizonVoiceAgentBot"]["Properties"]["AutoBuildBotLocales"] is True
    bot_locale = template["Resources"]["HorizonVoiceAgentBot"]["Properties"]["BotLocales"][0]
    assert "VoiceSettings" not in bot_locale
    unified_speech = bot_locale["UnifiedSpeechSettings"]["SpeechFoundationModel"]
    assert unified_speech["ModelArn"] == (
        "arn:${AWS::Partition}:bedrock:${AWS::Region}::foundation-model/${NovaSonicModelId}"
    )
    assert unified_speech["VoiceId"] == "Matthew"
    lex_role_statements = [
        statement
        for policy in template["Resources"]["HorizonLexBotRole"]["Properties"]["Policies"]
        for statement in policy["PolicyDocument"]["Statement"]
    ]
    assert any(
        statement.get("Action") == "bedrock:InvokeModel"
        and statement.get("Resource")
        == "arn:${AWS::Partition}:bedrock:${AWS::Region}::foundation-model/${NovaSonicModelId}"
        for statement in lex_role_statements
    )
    bot_intents = template["Resources"]["HorizonVoiceAgentBot"]["Properties"]["BotLocales"][0]["Intents"]
    assert {intent["Name"] for intent in bot_intents} == {"QinConnectIntent", "FallbackIntent"}
    assert template["Outputs"]["NovaSonicModelId"]["Value"] == "NovaSonicModelId"
    assert template["Outputs"]["NovaSonicSpeechModelArn"]["Value"] == (
        "arn:${AWS::Partition}:bedrock:${AWS::Region}::foundation-model/${NovaSonicModelId}"
    )
    voice_content = json.loads(template["Resources"]["HorizonInboundFlow"]["Properties"]["Content"])
    assert voice_content["StartAction"] == "horizon-recording-analytics"
    recording = next(
        action for action in voice_content["Actions"] if action["Identifier"] == "horizon-recording-analytics"
    )
    assert recording["Type"] == "UpdateContactRecordingAndAnalyticsBehavior"
    assert recording["Parameters"]["VoiceBehavior"]["VoiceRecordingBehavior"]["IVRRecordingBehavior"] == "Enabled"
    assert recording["Parameters"]["VoiceBehavior"]["VoiceAnalyticsBehavior"]["AnalyticsModes"] == [
        "PostContact",
        "AutomatedInteraction",
    ]
    assert not any(
        action["Identifier"] == "horizon-select-conversation-mode" for action in voice_content["Actions"]
    )
    nova_voice = next(
        action for action in voice_content["Actions"] if action["Identifier"] == "horizon-nova-sonic-voice"
    )
    assert nova_voice["Type"] == "UpdateContactTextToSpeechVoice"
    assert nova_voice["Parameters"]["TextToSpeechVoice"] == "Matthew"
    assert nova_voice["Parameters"]["TextToSpeechEngine"] == "generative"
    q_session = next(
        action for action in voice_content["Actions"] if action["Identifier"] == "horizon-create-q-session"
    )
    assert q_session["Type"] == "CreateWisdomSession"
    assert q_session["Parameters"]["WisdomAssistantArn"] == "${ConnectAiAssistantArn}"
    q_session_store = next(
        action for action in voice_content["Actions"] if action["Identifier"] == "horizon-store-q-session"
    )
    assert q_session_store["Type"] == "UpdateContactData"
    assert q_session_store["Parameters"]["WisdomSessionArn"] == "$.Wisdom.SessionArn"
    agent_return = next(
        action for action in voice_content["Actions"] if action["Identifier"] == "horizon-q-return"
    )
    assert agent_return["Parameters"]["ComparisonValue"] == "$.Lex.SessionAttributes.Tool"
    assert {condition["Condition"]["Operands"][0] for condition in agent_return["Transitions"]["Conditions"]} >= {
        "Complete",
        "COMPLETE",
        "Escalate",
        "ESCALATE",
        "CreateMaintenanceCase",
        "CREATE_MAINTENANCE_CASE",
    }
    voice_case_create = next(
        action for action in voice_content["Actions"] if action["Identifier"] == "horizon-case-create"
    )
    assert voice_case_create["Parameters"]["LambdaInvocationAttributes"]["caseAction"] == "create"
    assert voice_case_create["Parameters"]["LambdaInvocationAttributes"]["caseDescription"] == (
        "$.Lex.SessionAttributes.caseDescription"
    )
    fallback_intent = next(
        intent
        for intent in template["Resources"]["HorizonVoiceAgentBot"]["Properties"]["BotLocales"][0]["Intents"]
        if intent["Name"] == "FallbackIntent"
    )
    assert "FulfillmentCodeHook" not in fallback_intent
    q_intent = next(intent for intent in bot_intents if intent["Name"] == "QinConnectIntent")
    assert q_intent["ParentIntentSignature"] == "AMAZON.QInConnectIntent"
    assert q_intent["QInConnectIntentConfiguration"]["QInConnectAssistantConfiguration"]["AssistantArn"] == (
        "ConnectAiAssistantArn"
    )
    assert "CodeHookSpecification" not in template["Resources"]["HorizonVoiceAgentAlias"]["Properties"]["BotAliasLocaleSettings"][0]["BotAliasLocaleSetting"]
    text_flow = template["Resources"]["HorizonTextTestFlow"]
    assert text_flow["Type"] == "AWS::Connect::ContactFlow"
    text_content = json.loads(text_flow["Properties"]["Content"])
    assert text_content["StartAction"] == "horizon-chat-returning-caller-check"
    assert all(action["Type"] != "UpdateContactRecordingBehavior" for action in text_content["Actions"])
    text_preflight = next(
        action for action in text_content["Actions"] if action["Identifier"] == "horizon-chat-returning-caller-check"
    )
    assert text_preflight["Parameters"]["LambdaInvocationAttributes"]["phoneNumber"] == "+19195550122"
    text_lex_action = next(
        action for action in text_content["Actions"] if action["Type"] == "ConnectParticipantWithLexBot"
    )
    assert text_lex_action["Parameters"]["LexSessionAttributes"]["channel"] == "chat"
    assert text_lex_action["Parameters"]["LexSessionAttributes"]["phoneNumber"] == "+19195550122"
    assert text_lex_action["Parameters"]["LexSessionAttributes"]["callbackNumberChoice"] == "called_from"
    text_q_session = next(
        action for action in text_content["Actions"] if action["Identifier"] == "horizon-chat-create-q-session"
    )
    assert text_q_session["Type"] == "CreateWisdomSession"
    text_agent_return = next(
        action for action in text_content["Actions"] if action["Identifier"] == "horizon-chat-q-return"
    )
    assert text_agent_return["Parameters"]["ComparisonValue"] == "$.Lex.SessionAttributes.Tool"
    chat_case_create = next(
        action for action in text_content["Actions"] if action["Identifier"] == "horizon-chat-case-create"
    )
    assert chat_case_create["Parameters"]["LambdaInvocationAttributes"]["caseAction"] == "create"
    assert any(action["Type"] == "InvokeLambdaFunction" for action in text_content["Actions"])
    assert any(action["Type"] == "TransferContactToQueue" for action in text_content["Actions"])
    environment = template["Resources"]["HorizonVoiceAgentFunction"]["Properties"]["Environment"]["Variables"]
    assert environment["HORIZON_CASE_WORK_ORDER_STATUS_FIELD_ID"] == "HorizonWorkOrderStatus.FieldId"
    assert environment["HORIZON_CASE_SCHEDULED_FOR_FIELD_ID"] == "HorizonScheduledFor.FieldId"
    assert environment["HORIZON_CASE_TECHNICIAN_FIELD_ID"] == "HorizonTechnician.FieldId"
    assert environment["HORIZON_CASE_CALLBACK_PHONE_FIELD_ID"] == "HorizonCallbackPhone.FieldId"
    assert environment["HORIZON_PROPERTY_API_AUTH"] == "aws_iam"
    assert "HasManagedPrompts" not in template["Conditions"]
    lex_association = template["Resources"]["HorizonLexBotIntegration"]
    assert lex_association["Type"] == "AWS::Connect::IntegrationAssociation"
    assert lex_association["Properties"]["IntegrationType"] == "LEX_BOT"


def test_legacy_conversation_configuration_is_removed() -> None:
    state_template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/01-state.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    assert not any("AppConfig" in name or "KnowledgeSession" in name for name in state_template["Resources"])
    assert not any(
        name.startswith("AppConfig") or name.startswith("KnowledgeAgentConfig") or name.startswith("KnowledgeSession")
        for name in state_template["Outputs"]
    )

    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/06-connect-config.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    function = template["Resources"]["HorizonVoiceAgentFunction"]
    environment = function["Properties"]["Environment"]["Variables"]
    assert not any(
        name.startswith("HORIZON_KNOWLEDGE_")
        or name.startswith("HORIZON_CONVERSATION_")
        or name.startswith("HORIZON_PROMPT_")
        or name.startswith("AWS_APPCONFIG_")
        for name in environment
    )
    assert function["Properties"]["Architectures"] == ["arm64"]
    assert "Layers" not in function["Properties"]
    policy_statements = [
        statement
        for policy in function["Properties"]["Policies"]
        if isinstance(policy, dict) and "Statement" in policy
        for statement in policy["Statement"]
    ]
    actions = {
        action
        for statement in policy_statements
        for action in (statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]])
    }
    assert "bedrock:Retrieve" not in actions
    assert not {"appconfig:StartConfigurationSession", "appconfig:GetLatestConfiguration"} & actions
    assert "bedrock:GetPrompt" not in actions
    assert not {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"} & actions
    q_intent = next(
        intent
        for intent in template["Resources"]["HorizonVoiceAgentBot"]["Properties"]["BotLocales"][0]["Intents"]
        if intent["Name"] == "QinConnectIntent"
    )
    assert q_intent["ParentIntentSignature"] == "AMAZON.QInConnectIntent"
    assert "FulfillmentCodeHook" not in q_intent


def test_connect_ai_stack_declares_native_agentic_self_service_boundary() -> None:
    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/05-connect-ai.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    resources = template["Resources"]
    resource_types = {resource["Type"] for resource in resources.values()}
    assert {
        "AWS::Wisdom::AIPrompt",
        "AWS::Wisdom::AIPromptVersion",
        "AWS::Wisdom::AIAgent",
        "AWS::Wisdom::AIAgentVersion",
        "AWS::AppIntegrations::Application",
        "AWS::Connect::IntegrationAssociation",
        "AWS::Connect::SecurityProfile",
        "AWS::Lambda::Function",
        "AWS::IAM::Role",
    } <= resource_types
    assert template["Parameters"]["ConnectAiAssistantArn"]["Type"] == "String"
    assert template["Parameters"]["ConnectMcpIntegrationIdentifier"]["Type"] == "String"
    assert template["Parameters"]["AgentCoreGatewayId"]["Type"] == "String"
    application = resources["HorizonAgentCoreMcpApplicationV2"]
    assert application["Properties"]["ApplicationType"] == "MCP_SERVER"
    assert application["Properties"]["Namespace"] == "AgentCoreGatewayId"
    assert application["Properties"]["ApplicationSourceConfig"]["ExternalUrlConfig"]["AccessUrl"] == (
        "AgentCoreGatewayUrl"
    )
    association_types = {
        resource["Properties"]["IntegrationType"]
        for resource in resources.values()
        if resource["Type"] == "AWS::Connect::IntegrationAssociation"
    }
    assert association_types == {"APPLICATION"}
    prompt = resources["HorizonVoiceOrchestrationPrompt"]["Properties"]
    assert prompt["Type"] == "ORCHESTRATION"
    assert prompt["ApiFormat"] == "MESSAGES"
    prompt_text = prompt["TemplateConfiguration"]["TextFullAIPromptEditTemplateConfiguration"]["Text"]
    assert "continuous conversation" in prompt_text
    assert "What maintenance issue would you like help with today?" in prompt_text
    assert "search_knowledge_base" in prompt_text
    assert "CreateMaintenanceCase" in prompt_text
    assert "explicit affirmative confirmation" in prompt_text
    prompt_version = resources["HorizonVoiceOrchestrationPromptVersion"]
    assert prompt_version["Type"] == "AWS::Wisdom::AIPromptVersion"
    assert prompt_version["Properties"]["AssistantId"] == [1, ["/", "ConnectAiAssistantArn"]]
    assert prompt_version["Properties"]["AIPromptId"] == "HorizonVoiceOrchestrationPrompt.AIPromptId"
    agent = resources["HorizonVoiceOrchestrationAgentV2"]["Properties"]
    assert agent["Type"] == "ORCHESTRATION"
    assert "HorizonVoiceOrchestrationPromptVersion" in resources["HorizonVoiceOrchestrationAgentV2"]["DependsOn"]
    orchestration = agent["Configuration"]["OrchestrationAIAgentConfiguration"]
    assert orchestration["OrchestrationAIPromptId"] == "HorizonVoiceOrchestrationPromptVersion.AIPromptVersionId"
    assert {tool["ToolType"] for tool in orchestration["ToolConfigurations"]} == {
        "RETURN_TO_CONTROL",
        "MODEL_CONTEXT_PROTOCOL",
    }
    mcp_tool = next(tool for tool in orchestration["ToolConfigurations"] if tool["ToolType"] == "MODEL_CONTEXT_PROTOCOL")
    assert mcp_tool["ToolId"] == (
        "gateway_${AgentCoreGatewayId}__horizonknowledgetools___search_knowledge_base"
    )
    case_tool = next(tool for tool in orchestration["ToolConfigurations"] if tool["ToolName"] == "CreateMaintenanceCase")
    assert case_tool["ToolType"] == "RETURN_TO_CONTROL"
    assert case_tool["ToolId"] == "CREATE_MAINTENANCE_CASE"
    assert case_tool["InputSchema"]["required"] == ["caseDescription", "caseCategory", "caseSeverity"]
    assert case_tool["InputSchema"]["properties"]["caseSeverity"]["enum"] == ["low", "normal", "high"]
    assert "maxLength" not in case_tool["InputSchema"]["properties"]["caseDescription"]
    assert "maxLength" not in case_tool["InputSchema"]["properties"]["caseSummary"]
    agent_version = resources["HorizonVoiceOrchestrationAgentVersion"]
    assert agent_version["Type"] == "AWS::Wisdom::AIAgentVersion"
    assert agent_version["Properties"]["AssistantId"] == [1, ["/", "ConnectAiAssistantArn"]]
    assert agent_version["Properties"]["AIAgentId"] == "HorizonVoiceOrchestrationAgentV2.AIAgentId"
    assert agent_version["Properties"]["ModifiedTimeSeconds"] == "HorizonVoiceOrchestrationAgentV2.ModifiedTimeSeconds"
    security_profile = resources["HorizonVoiceMcpSecurityProfile"]["Properties"]
    assert security_profile["Permissions"] == ["Wisdom.View"]
    assert security_profile["Applications"] == [
        {
            "Namespace": "AgentCoreGatewayId",
            "ApplicationPermissions": ["horizonknowledgetools___search_knowledge_base"],
            "Type": "MCP",
        }
    ]
    assert template["Outputs"]["ConnectAiAssistantArn"]["Value"] == "ConnectAiAssistantArn"
    binding = resources["HorizonOrchestrationBinding"]
    assert binding["Type"] == "Custom::ConnectOrchestrationBinding"
    assert "HorizonVoiceOrchestrationAgentV2" in binding["DependsOn"]
    assert "HorizonVoiceOrchestrationAgentVersion" in binding["DependsOn"]
    assert binding["Properties"]["AIAgentId"] == "HorizonVoiceOrchestrationAgentVersion.AIAgentVersionId"
    security_binding = resources["HorizonVoiceSecurityProfileBinding"]
    assert security_binding["Type"] == "Custom::ConnectAiSecurityProfileBinding"
    assert "HorizonVoiceMcpSecurityProfile" in security_binding["DependsOn"]
    assert "HorizonVoiceOrchestrationAgentVersion" in security_binding["DependsOn"]
    assert security_binding["Properties"]["AIAgentArn"] == "HorizonVoiceOrchestrationAgentVersion.AIAgentArn"
    assert resources["HorizonOrchestrationBindingFunction"]["Properties"]["Handler"] == "index.handler"
    binding_actions = resources["HorizonOrchestrationBindingRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"][1]["Action"]
    assert {"wisdom:GetAssistant", "wisdom:UpdateAssistantAIAgent"} <= set(binding_actions)
    security_binding_actions = next(
        statement["Action"]
        for statement in resources["HorizonOrchestrationBindingRole"]["Properties"]["Policies"][0]["PolicyDocument"]["Statement"]
        if "connect:AssociateSecurityProfiles" in statement["Action"]
    )
    assert {"connect:AssociateSecurityProfiles", "connect:DisassociateSecurityProfiles"} <= set(
        security_binding_actions
    )


def test_knowledge_stack_declares_s3_source_and_s3_vectors_bedrock_boundary() -> None:
    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/03-knowledge.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    resources = template["Resources"]
    resource_types = {resource["Type"] for resource in resources.values()}
    assert "AWS::S3::Bucket" in resource_types
    assert "AWS::S3Vectors::VectorBucket" in resource_types
    assert "AWS::S3Vectors::Index" in resource_types
    assert "AWS::IAM::Role" in resource_types
    assert "AWS::Bedrock::KnowledgeBase" in resource_types
    assert "AWS::Bedrock::DataSource" in resource_types

    vector_index = resources["HorizonKnowledgeVectorIndex"]["Properties"]
    assert vector_index["DataType"] == "float32"
    assert vector_index["DistanceMetric"] == "cosine"
    assert vector_index["Dimension"] == "EmbeddingDimension"
    assert vector_index["IndexName"] == "VectorIndexName"

    knowledge_base = resources["HorizonKnowledgeBase"]["Properties"]
    assert knowledge_base["KnowledgeBaseConfiguration"]["Type"] == "VECTOR"
    assert knowledge_base["StorageConfiguration"]["Type"] == "S3_VECTORS"
    s3_vectors = knowledge_base["StorageConfiguration"]["S3VectorsConfiguration"]
    assert s3_vectors["IndexArn"] == "HorizonKnowledgeVectorIndex"
    assert set(s3_vectors) == {"IndexArn"}

    source = resources["HorizonKnowledgeDataSource"]["Properties"]
    assert source["DataSourceConfiguration"]["Type"] == "S3"
    assert source["DataSourceConfiguration"]["S3Configuration"]["InclusionPrefixes"] == ["knowledge/v1/"]
    assert template["Outputs"]["KnowledgeBaseId"]["Value"] == "HorizonKnowledgeBase"
    assert template["Outputs"]["KnowledgeDataSourceId"]["Value"] == "HorizonKnowledgeDataSource"

    policy_documents = resources["HorizonKnowledgeBaseRole"]["Properties"]["Policies"]
    statements = [
        statement
        for policy in policy_documents
        for statement in policy["PolicyDocument"]["Statement"]
    ]
    actions = {
        action
        for statement in statements
        for action in (statement["Action"] if isinstance(statement["Action"], list) else [statement["Action"]])
    }
    assert {"s3:ListBucket", "s3:GetObject", "bedrock:InvokeModel"} <= actions
    assert {"s3vectors:PutVectors", "s3vectors:QueryVectors", "s3vectors:GetIndex"} <= actions


def test_agentcore_stack_declares_only_native_knowledge_target() -> None:
    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/05-agentcore.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    assert "FoundationModelId" not in template["Parameters"]
    resources = template["Resources"]
    assert "HorizonAgentCoreKnowledgeConnectTarget" in resources
    assert "HorizonAgentCoreConnectTarget" not in resources
    assert not any("Harness" in name or "Memory" in name for name in resources)
    knowledge_target = resources["HorizonAgentCoreKnowledgeConnectTarget"]
    knowledge_tool = knowledge_target["Properties"]["TargetConfiguration"]["Mcp"]["Lambda"]["ToolSchema"]["InlinePayload"][0]
    assert knowledge_tool["Name"] == "search_knowledge_base"
    target_policy = resources["HorizonAgentCoreTargetFunction"]["Properties"]["Policies"][1]["Statement"][0]
    assert target_policy["Action"] == "bedrock:Retrieve"
    gateway = resources["HorizonAgentCoreConnectGateway"]["Properties"]
    assert gateway["AuthorizerType"] == "CUSTOM_JWT"
    assert gateway["AuthorizerConfiguration"]["CustomJWTAuthorizer"]["DiscoveryUrl"] == (
        "https://${ConnectInstanceAlias}.my.connect.aws/.well-known/openid-configuration"
    )
    assert template["Outputs"]["GatewayUrl"]["Value"] == "HorizonAgentCoreConnectGateway.GatewayUrl"
    assert template["Outputs"]["KnowledgeGatewayTargetId"]["Value"] == "HorizonAgentCoreKnowledgeConnectTarget.TargetId"


def test_application_stack_declares_read_only_case_media_boundary() -> None:
    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/08-application.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    function = template["Resources"]["HorizonApplicationApi"]
    policy_documents = [item["Statement"] for item in function["Properties"]["Policies"] if isinstance(item, dict) and "Statement" in item]
    statements = [statement for document in policy_documents for statement in document]
    actions = set()
    for statement in statements:
        value = statement.get("Action", [])
        actions.update({value} if isinstance(value, str) else {action for action in value if isinstance(action, str)})
    assert {"cases:SearchCases", "cases:GetCase", "cases:SearchRelatedItems"} <= actions
    assert {"connect:DescribeContact", "connect:ListContactReferences", "connect:ListAssociatedContacts"} <= actions
    assert "s3:GetObject" in actions
    environment = function["Properties"]["Environment"]["Variables"]
    assert environment["HORIZON_CONNECT_INSTANCE_ID"] == "ConnectInstanceId"
    assert "HORIZON_CASES_DOMAIN_ID" in environment


def test_application_stack_uses_admin_provisioned_cognito_managed_login() -> None:
    template = yaml.load(
        (ROOT / "infrastructure/cloudformation/stacks/08-application.yaml").read_text(),
        Loader=CloudFormationLoader,
    )
    user_pool = template["Resources"]["HorizonUserPool"]["Properties"]
    assert user_pool["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert user_pool["AccountRecoverySetting"]["RecoveryMechanisms"] == [{"Name": "admin_only", "Priority": 1}]
    assert template["Resources"]["HorizonUserPoolDomain"]["Type"] == "AWS::Cognito::UserPoolDomain"
    client = template["Resources"]["HorizonUserPoolClient"]["Properties"]
    assert client["AllowedOAuthFlowsUserPoolClient"] is True
    assert client["AllowedOAuthFlows"] == ["code"]
    assert client["CallbackURLs"] == ["CognitoCallbackUrl"]
    environment = template["Resources"]["HorizonApplicationApi"]["Properties"]["Environment"]["Variables"]
    assert "HORIZON_COGNITO_HOSTED_UI_URL" in environment


class _FakeConnect:
    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []

    def associate_phone_number_contact_flow(self, **kwargs):
        self.calls.append(("associate", kwargs))

    def disassociate_phone_number_contact_flow(self, **kwargs):
        self.calls.append(("disassociate", kwargs))

class _FakeCases:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get_template(self, **kwargs):
        self.calls.append(("get", kwargs))
        return {
            "name": "Maintenance",
            "description": "Maintenance template",
            "layoutConfiguration": {"defaultLayout": "layout-1"},
            "requiredFields": [{"fieldId": "field-1"}],
            "status": "Active",
            "rules": [],
        }

    def update_template(self, **kwargs):
        self.calls.append(("update", kwargs))


def test_custom_resource_actions_are_idempotent_contracts() -> None:
    connect = _FakeConnect()
    cases = _FakeCases()
    phone_result = _handle(
        {
            "RequestType": "Create",
            "ResourceProperties": {
                "Action": "AssociatePhoneFlow",
                "InstanceId": "instance-1",
                "PhoneNumberId": "phone-1",
                "ContactFlowId": "flow-1",
            },
        },
        None,
        connect_client=connect,
        cases_client=cases,
    )
    tag_result = _handle(
        {
            "RequestType": "Update",
            "ResourceProperties": {
                "Action": "PropagateCaseTemplateTags",
                "DomainId": "domain-1",
                "TemplateId": "template-1",
                "TagKey": "horizon:case-type",
                "TagValue": "maintenance",
            },
        },
        None,
        connect_client=connect,
        cases_client=cases,
    )
    assert phone_result["PhysicalResourceId"] == "phone-flow:instance-1:phone-1"
    assert tag_result["PhysicalResourceId"] == "case-template-tags:domain-1:template-1"
    assert connect.calls[0][0] == "associate"
    assert cases.calls[1][0] == "update"
    assert cases.calls[1][1]["tagPropagationConfigurations"] == [
        {"resourceType": "Cases", "tagMap": {"horizon:case-type": "maintenance"}}
    ]
