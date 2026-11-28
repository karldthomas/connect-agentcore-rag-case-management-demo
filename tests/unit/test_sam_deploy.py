from __future__ import annotations

from infrastructure.cloudformation.sam_deploy import _provided_parameters


def test_provided_parameters_omits_empty_optional_values() -> None:
    assert _provided_parameters(
        {
            "ConnectCsrQueueId": "",
            "ConnectPhoneNumberId": "  ",
            "EnvironmentName": "dev",
            "ReleaseId": "nova-sonic-default-20261127-v1",
        }
    ) == {
        "EnvironmentName": "dev",
        "ReleaseId": "nova-sonic-default-20261127-v1",
    }
