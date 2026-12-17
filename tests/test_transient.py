"""The SDKs are not installed in CI, so these stand-ins copy the names and attributes of the
exceptions each one raises."""

import unittest
import urllib.error

from anomaly_alerts.providers.base import transient


class HttpResponseError(Exception):  # azure-core
    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class ServiceRequestError(Exception):  # azure-core: no answer at all
    pass


class GoogleAPICallError(Exception):  # google-api-core: code is the HTTP status
    code = None


class ServiceUnavailable(GoogleAPICallError):
    code = 503


class DeadlineExceeded(GoogleAPICallError):
    code = 504


class PermissionDenied(GoogleAPICallError):
    code = 403


class ClientError(Exception):  # botocore
    def __init__(self, code, status):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class TransientTests(unittest.TestCase):
    def test_azure_monitor_busy_is_transient(self):
        self.assertTrue(transient(HttpResponseError("invalid status 'Unknown'", 529)))
        self.assertTrue(transient(ServiceRequestError("no answer")))
        self.assertFalse(transient(HttpResponseError("AuthorizationFailed", 403)))

    def test_http_status_codes(self):
        for code in (408, 429, 500, 502, 503, 504, 529):
            self.assertTrue(transient(HttpResponseError("x", code)), code)
        for code in (400, 401, 403, 404):
            self.assertFalse(transient(HttpResponseError("x", code)), code)

    def test_urllib_too_many_requests(self):
        err = urllib.error.HTTPError("https://x", 429, "Too Many Requests", None, None)
        self.assertTrue(transient(err))
        err = urllib.error.HTTPError("https://x", 400, "Bad Request", None, None)
        self.assertFalse(transient(err))

    def test_google_api_errors(self):
        self.assertTrue(transient(ServiceUnavailable("down")))
        self.assertTrue(transient(DeadlineExceeded("slow")))
        self.assertFalse(transient(PermissionDenied("no")))

    def test_aws_throttling_and_server_errors(self):
        self.assertTrue(transient(ClientError("Throttling", 400)))
        self.assertTrue(transient(ClientError("InternalFailure", 500)))
        self.assertFalse(transient(ClientError("AccessDenied", 403)))

    def test_network_and_other_errors(self):
        self.assertTrue(transient(TimeoutError()))
        self.assertTrue(transient(ConnectionResetError()))
        self.assertFalse(transient(RuntimeError("boom")))
        self.assertFalse(transient(KeyError("metric")))


if __name__ == "__main__":
    unittest.main()
