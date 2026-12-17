# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

from os import environ, getpid

from opentelemetry.resource.detector.azure._utils import (
    _get_azure_resource_uri,
    _get_azure_subscription_id,
    _is_on_functions,
)
from opentelemetry.sdk.resources import Resource, ResourceDetector
from opentelemetry.semconv.resource import (
    CloudPlatformValues,
    CloudProviderValues,
    ResourceAttributes,
)

from ._constants import (
    _AZURE_RESOURCE_GROUP_NAME_RESOURCE_ATTRIBUTE,
    _FUNCTIONS_ATTRIBUTE_ENV_VARS,
    _FUNCTIONS_INSTANCE_ID_ENV_VARS,
    _REGION_NAME,
    _WEBSITE_RESOURCE_GROUP,
    _WEBSITE_SITE_NAME,
)


class AzureFunctionsResourceDetector(ResourceDetector):
    # pylint: disable=no-self-use
    def is_process_dependent(self) -> bool:
        return True

    def detect(self) -> Resource:
        attributes = {}
        if _is_on_functions():
            website_site_name = environ.get(_WEBSITE_SITE_NAME)
            if website_site_name:
                attributes[ResourceAttributes.SERVICE_NAME] = website_site_name
            attributes[ResourceAttributes.PROCESS_PID] = getpid()
            attributes[ResourceAttributes.CLOUD_PROVIDER] = CloudProviderValues.AZURE.value
            attributes[ResourceAttributes.CLOUD_PLATFORM] = CloudPlatformValues.AZURE_FUNCTIONS.value
            cloud_region = environ.get(_REGION_NAME)
            if cloud_region:
                attributes[ResourceAttributes.CLOUD_REGION] = cloud_region
            subscription_id = _get_azure_subscription_id()
            if subscription_id:
                attributes[ResourceAttributes.CLOUD_ACCOUNT_ID] = subscription_id
            resource_group = environ.get(_WEBSITE_RESOURCE_GROUP)
            if resource_group:
                attributes[_AZURE_RESOURCE_GROUP_NAME_RESOURCE_ATTRIBUTE] = resource_group
            azure_resource_uri = _get_azure_resource_uri()
            if azure_resource_uri:
                attributes[ResourceAttributes.CLOUD_RESOURCE_ID] = azure_resource_uri
            for env_var in _FUNCTIONS_INSTANCE_ID_ENV_VARS:
                instance_id = environ.get(env_var)
                if instance_id:
                    attributes[ResourceAttributes.FAAS_INSTANCE] = instance_id
                    break
            for key, env_var in _FUNCTIONS_ATTRIBUTE_ENV_VARS.items():
                value = environ.get(env_var)
                if value:
                    if key == ResourceAttributes.FAAS_MAX_MEMORY:
                        try:
                            value = int(value) * 1024 * 1024
                        except ValueError:
                            continue
                    attributes[key] = value

        return Resource(attributes)
