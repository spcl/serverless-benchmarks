# Copyright 2020-2025 ETH Zurich and the SeBS authors. All rights reserved.
"""HTTP trigger of functions on Kubernetes-based serverless platforms."""

import concurrent.futures
from typing import Any, Dict, Optional

from sebs.faas.function import ExecutionResult, Trigger


class HTTPTrigger(Trigger):
    """Invoke a function through the HTTP endpoint of the platform.

    Ingresses such as Kourier route requests by the Host header. Thus, the
    trigger can address the ingress directly and set the function's host name,
    which does not need to resolve.

    Attributes:
        url: Endpoint of the function or the ingress
        host: Host name of the function, if different from the URL
    """

    def __init__(self, url: str, host: Optional[str] = None):
        """Initialize the trigger.

        Args:
            url: Endpoint of the function or the ingress
            host: Host name of the function, if different from the URL
        """
        super().__init__()
        self.url = url
        self.host = host

    @staticmethod
    def typename() -> str:
        """Get the type name of the trigger.

        Returns:
            Type name
        """
        return "Kubernetes.HTTPTrigger"

    @staticmethod
    def trigger_type() -> Trigger.TriggerType:
        """Get the trigger type.

        Returns:
            HTTP trigger type
        """
        return Trigger.TriggerType.HTTP

    def sync_invoke(self, payload: Dict[str, Any]) -> ExecutionResult:
        """Invoke the function and wait for the result.

        Args:
            payload: Function input

        Returns:
            Result of the invocation
        """
        headers = [f"Host: {self.host}"] if self.host else None
        return self._http_invoke(payload, self.url, headers=headers)

    def async_invoke(self, payload: Dict[str, Any]) -> concurrent.futures.Future:
        """Invoke the function in a background thread.

        Args:
            payload: Function input

        Returns:
            Future with the result of the invocation
        """
        pool = concurrent.futures.ThreadPoolExecutor()
        return pool.submit(self.sync_invoke, payload)

    def serialize(self) -> Dict[str, Any]:
        """Serialize the trigger.

        Returns:
            Dictionary with trigger type, URL, and host
        """
        return {"type": "HTTP", "url": self.url, "host": self.host}

    @staticmethod
    def deserialize(obj: Dict[str, Any]) -> Trigger:
        """Deserialize the trigger.

        Args:
            obj: Serialized trigger

        Returns:
            HTTP trigger
        """
        return HTTPTrigger(obj["url"], obj.get("host"))
