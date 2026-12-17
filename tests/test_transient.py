import unittest
import urllib.error

from anomaly_alerts.providers.base import transient


class Status(Exception):
    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code


class TransientTests(unittest.TestCase):
    def test_azure_monitor_busy_is_transient(self):
        from azure.core.exceptions import HttpResponseError, ServiceRequestError

        busy = HttpResponseError("Operation returned an invalid status 'Unknown'")
        busy.status_code = 529  # the query service is overloaded
        self.assertTrue(transient(busy))
        self.assertTrue(transient(ServiceRequestError("no answer")))
        denied = HttpResponseError("AuthorizationFailed")
        denied.status_code = 403
        self.assertFalse(transient(denied))

    def test_http_status_codes(self):
        for code in (408, 429, 500, 502, 503, 504, 529):
            self.assertTrue(transient(Status(code)), code)
        for code in (400, 401, 403, 404):
            self.assertFalse(transient(Status(code)), code)

    def test_urllib_too_many_requests(self):
        err = urllib.error.HTTPError("https://x", 429, "Too Many Requests", None, None)
        self.assertTrue(transient(err))
        err = urllib.error.HTTPError("https://x", 400, "Bad Request", None, None)
        self.assertFalse(transient(err))

    def test_google_api_errors(self):
        from google.api_core import exceptions

        self.assertTrue(transient(exceptions.ServiceUnavailable("down")))
        self.assertTrue(transient(exceptions.DeadlineExceeded("slow")))
        self.assertFalse(transient(exceptions.PermissionDenied("no")))
        self.assertFalse(transient(exceptions.InvalidArgument("bad filter")))

    def test_aws_throttling_and_server_errors(self):
        from botocore.exceptions import ClientError

        def client_error(code, status):
            body = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}
            return ClientError(body, "GetMetricData")

        self.assertTrue(transient(client_error("Throttling", 400)))
        self.assertTrue(transient(client_error("InternalFailure", 500)))
        self.assertFalse(transient(client_error("AccessDenied", 403)))

    def test_network_and_other_errors(self):
        self.assertTrue(transient(TimeoutError()))
        self.assertTrue(transient(ConnectionResetError()))
        self.assertFalse(transient(RuntimeError("boom")))
        self.assertFalse(transient(KeyError("metric")))


if __name__ == "__main__":
    unittest.main()
