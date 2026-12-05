# Copyright 2025 Metrc, LLC
# SPDX-License-Identifier: MIT
"""Tests for the Retail ID API client, using examples from the integration guide."""

import base64
import io
import json
import socket
import threading
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from retailid import (
    Association,
    AuthenticationError,
    NotFoundError,
    RateLimitError,
    RetailIdClient,
    RetailIdConfig,
    RetailIdConfigError,
    RetailIdTimeoutError,
    ServerError,
    UnprocessableError,
    errors,
    load_config,
    short_code_from_url,
)

LICENSE = "837-XYZ"
LABEL = "1A4060300007777000000001"
SOURCE_LABEL = "1A4080300007747000000001"
QR_A = "https://1a4.com/ZScU6dsbUk98nsJEAA"
QR_B = "https://1a4.com/ZScU6dsbUk98nsJEAB"
QR_C = "https://1a4.com/ZScU6dsbUk98nsJEAC"


def _headers(values=None):
    message = Message()
    for name, value in (values or {}).items():
        message[name] = value
    return message


class FakeResponse:
    """A queued response: status, JSON payload and headers."""

    def __init__(self, payload, status=200, headers=None):
        self.status = status
        self.body = b"" if payload is None else json.dumps(payload).encode()
        self.headers = headers or {}


class FakeHandler(urllib.request.BaseHandler):
    """
    A urllib handler that records each request and replays queued responses.

    It sits in a real ``OpenerDirector`` ahead of the network handlers, so
    urllib itself builds the request and turns non-2xx responses into
    ``HTTPError`` exactly as it would for a real server.
    """

    handler_order = 100  # before the default HTTP(S) handlers

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def https_open(self, request):
        parts = urlsplit(request.full_url)
        body = request.data
        self.calls.append(
            {
                "method": request.get_method(),
                "path": parts.path,
                "query": {k: v[0] for k, v in parse_qs(parts.query).items()},
                # urllib capitalizes header names ("Content-type"); compare lower-case.
                "headers": {k.lower(): v for k, v in request.header_items()},
                "json": json.loads(body) if body else None,
                "timeout": request.timeout,
            }
        )
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        result = urllib.response.addinfourl(
            io.BytesIO(response.body),
            _headers(response.headers),
            request.full_url,
            response.status,
        )
        result.msg = "fake"
        return result

    http_open = https_open


class FakeOpener(urllib.request.OpenerDirector):
    """A real opener (``build_opener`` defaults) whose network calls go to a FakeHandler."""

    def __init__(self, *responses):
        super().__init__()
        self.fake = FakeHandler(responses)
        default = urllib.request.build_opener(self.fake)
        for handler in default.handlers:
            self.add_handler(handler)

    @property
    def calls(self):
        return self.fake.calls


def ok(payload, status=200, headers=None):
    return FakeResponse(payload, status, headers)


def make_client(*responses, **kwargs):
    opener = FakeOpener(*responses)
    sleeps = []
    client = RetailIdClient(
        "vendor-key",
        "user-key",
        state_code="md",
        opener=opener,
        sleep=sleeps.append,
        **kwargs,
    )
    return client, opener, sleeps


class TestClientSetup:
    def test_base_url_from_state_code(self):
        client, _, _ = make_client()
        assert client.base_url == "https://api-md.metrc.com"

    def test_base_url_override(self):
        client = RetailIdClient("v", "u", base_url="https://sandbox-api-md.metrc.com/")
        assert client.base_url == "https://sandbox-api-md.metrc.com"

    def test_requires_keys_and_location(self):
        with pytest.raises(ValueError):
            RetailIdClient("", "u", state_code="md")
        with pytest.raises(ValueError):
            RetailIdClient("v", "u")

    def test_basic_auth_header_and_repr_hide_keys(self):
        client, transport, _ = make_client(ok([]))
        client.get_facilities()
        expected = base64.b64encode(b"vendor-key:user-key").decode()
        assert transport.calls[0]["headers"]["authorization"] == f"Basic {expected}"
        assert transport.calls[0]["headers"]["accept"] == "application/json"
        assert transport.calls[0]["headers"]["user-agent"] == "retailid-python"
        assert "vendor-key" not in repr(client)
        assert "user-key" not in repr(client)

    def test_timeout_is_passed_to_urllib(self):
        client, transport, _ = make_client(ok([]), timeout=12.5)
        client.get_facilities()
        assert transport.calls[0]["timeout"] == 12.5

    def test_close_only_closes_owned_opener(self):
        opener = FakeOpener()
        closed = []
        opener.close = lambda: closed.append(True)
        with RetailIdClient("v", "u", state_code="md", opener=opener):
            pass
        assert closed == []
        owned = RetailIdClient("v", "u", state_code="md")
        assert isinstance(owned.opener, urllib.request.OpenerDirector)
        owned.close()

    def test_get_sends_no_body_or_content_type(self):
        client, transport, _ = make_client(ok([]))
        client.get_facilities()
        assert transport.calls[0]["json"] is None
        assert "content-type" not in transport.calls[0]["headers"]

    def test_query_values_are_form_encoded(self):
        client, transport, _ = make_client(ok({"Eaches": []}))
        client.request("GET", "/x", license_number="A B&C", params={"flag": True, "skip": None})
        assert transport.calls[0]["query"] == {"licenseNumber": "A B&C", "flag": "True"}

    def test_auth_header_is_not_sent_to_redirect_target(self):
        client, transport, _ = make_client(
            ok(None, status=302, headers={"Location": "https://elsewhere.example/x"}),
            ok({"Eaches": []}),
        )
        client.receive(LICENSE, LABEL)
        assert "authorization" in transport.calls[0]["headers"]
        assert "authorization" not in transport.calls[1]["headers"]

    def test_connection_error_is_not_wrapped(self):
        client, _, _ = make_client(urllib.error.URLError(ConnectionRefusedError("refused")))
        with pytest.raises(urllib.error.URLError):
            client.get_facilities()

    def test_non_json_body_is_returned_as_text(self):
        client, transport, _ = make_client(ok(None))
        transport.fake.responses[0].body = b"\xef\xbb\xbf{\"Id\": 1}"
        assert client.request("GET", "/x") == {"Id": 1}
        client, transport, _ = make_client(ok(None, status=500), ok(None))
        transport.fake.responses[0].body = b"<html>oops</html>"
        transport.fake.responses[1].body = b"plain text"
        with pytest.raises(ServerError) as exc:
            client.generate(LICENSE, LABEL, 1)
        assert exc.value.body == "<html>oops</html>"


class TestConfig:
    def write(self, tmp_path, data):
        path = tmp_path / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_from_config_file(self, tmp_path):
        path = self.write(
            tmp_path,
            {"vendor_api_key": "vendor-key", "user_api_key": "user-key", "state_code": "co",
             "timeout": 5, "max_retries": 1},
        )
        opener = FakeOpener(ok([]))
        client = RetailIdClient.from_config(path, opener=opener)
        assert client.base_url == "https://api-co.metrc.com"
        assert client.timeout == 5.0
        assert client.max_retries == 1
        client.get_facilities()
        expected = base64.b64encode(b"vendor-key:user-key").decode()
        assert opener.calls[0]["headers"]["authorization"] == f"Basic {expected}"

    def test_base_url_and_env_var(self, tmp_path, monkeypatch):
        path = self.write(
            tmp_path,
            {"vendor_api_key": "v", "user_api_key": "u", "base_url": "https://sandbox.example/"},
        )
        monkeypatch.setenv("RETAILID_CONFIG", str(path))
        config = load_config()
        assert config.base_url == "https://sandbox.example/"
        assert RetailIdClient.from_config(config).base_url == "https://sandbox.example"

    def test_repr_hides_keys(self):
        config = RetailIdConfig("vendor-key", "user-key", state_code="md")
        assert "vendor-key" not in repr(config)
        assert "user-key" not in repr(config)

    @pytest.mark.parametrize(
        "data",
        [
            {"user_api_key": "u", "state_code": "md"},
            {"vendor_api_key": "v", "user_api_key": "", "state_code": "md"},
            {"vendor_api_key": "v", "user_api_key": "u"},
            ["not", "an", "object"],
        ],
    )
    def test_invalid_config(self, tmp_path, data):
        with pytest.raises(RetailIdConfigError):
            load_config(self.write(tmp_path, data))

    def test_missing_and_malformed_file(self, tmp_path):
        with pytest.raises(RetailIdConfigError, match="not found"):
            load_config(tmp_path / "nope.json")
        bad = tmp_path / "bad.json"
        bad.write_text("{", encoding="utf-8")
        with pytest.raises(RetailIdConfigError, match="not valid JSON"):
            load_config(bad)


class TestLabelPrinting:
    def test_get_facilities(self):
        client, transport, _ = make_client(ok([{"License": {"Number": LICENSE}}]))
        assert client.get_facilities() == [{"License": {"Number": LICENSE}}]
        assert transport.calls[0]["path"] == "/facilities/v2/"

    def test_get_allotment(self):
        client, transport, _ = make_client(
            ok([{"FacilityId": 1234, "FacilityLicenseNumber": LICENSE, "Allotment": 5000}])
        )
        [allotment] = client.get_allotment(LICENSE)
        assert allotment.facility_id == 1234
        assert allotment.facility_license_number == LICENSE
        assert allotment.allotment == 5000
        call = transport.calls[0]
        assert call["method"] == "GET"
        assert call["path"] == "/retailid/v2/allotment"
        assert call["query"] == {"licenseNumber": LICENSE}

    def test_generate(self):
        client, transport, _ = make_client(ok({"IssuanceId": "661d835f5f6fac1d7ee1f347"}))
        result = client.generate(LICENSE, LABEL, 3)
        assert result.issuance_id == "661d835f5f6fac1d7ee1f347"
        call = transport.calls[0]
        assert call["method"] == "POST"
        assert call["path"] == "/retailid/v2/generate"
        assert call["query"] == {"licenseNumber": LICENSE}
        assert call["json"] == {"PackageLabel": LABEL, "Quantity": 3}
        assert call["headers"]["content-type"] == "application/json"

    def test_generate_rejects_bad_quantity(self):
        client, _, _ = make_client()
        with pytest.raises(ValueError):
            client.generate(LICENSE, LABEL, 0)

    def test_packages_info(self):
        client, transport, _ = make_client(
            ok(
                [
                    {
                        "PackageLabel": LABEL,
                        "QrCount": 3,
                        "HasQrs": True,
                        "Issuances": [
                            {"LabelSet": 1, "LabelQuantity": 3, "CreatedAt": "2026-10-21T00:00:00Z"}
                        ],
                        "SiblingCount": 0,
                        "RequiresVerification": False,
                        "EstimatedBalance": 3,
                    }
                ]
            )
        )
        [info] = client.get_packages_info(LICENSE, [LABEL])
        assert info.package_label == LABEL
        assert info.qr_count == 3
        assert info.has_qrs is True
        assert info.issuances[0].label_set == 1
        assert info.issuances[0].label_quantity == 3
        assert info.requires_verification is False
        assert info.estimated_balance == 3
        assert transport.calls[0]["json"] == {"packageLabels": [LABEL]}

    def test_packages_info_chunks_by_ten(self):
        labels = [f"1A40603000077770000000{i:02d}" for i in range(23)]
        client, transport, _ = make_client(ok([]), ok([]), ok([]))
        client.get_packages_info(LICENSE, labels)
        sizes = [len(c["json"]["packageLabels"]) for c in transport.calls]
        assert sizes == [10, 10, 3]

    def test_packages_info_retries_server_error(self):
        client, transport, sleeps = make_client(ok({"Message": "boom"}, status=503), ok([]))
        assert client.get_packages_info(LICENSE, [LABEL]) == []
        assert len(transport.calls) == 2
        assert len(sleeps) == 1

    def test_available_tags_and_package(self):
        client, transport, _ = make_client(ok({"Data": [{"Label": LABEL}]}), ok({"Id": 1}))
        assert client.get_available_tags(LICENSE) == [{"Label": LABEL}]
        assert client.get_package(LICENSE, LABEL) == {"Id": 1}
        assert transport.calls[0]["path"] == "/tags/v2/package/available"
        assert transport.calls[1]["path"] == f"/packages/v2/{LABEL}"


class TestReceiving:
    RECEIVE = {
        "Eaches": [QR_A, QR_B, QR_C],
        "SiblingTags": [LABEL],
        "RequiresVerification": False,
        "QrCount": 3,
        "SomeNewField": "ignored",
    }

    def test_receive(self):
        client, transport, _ = make_client(ok(self.RECEIVE))
        result = client.receive(LICENSE, LABEL)
        assert result.eaches == [QR_A, QR_B, QR_C]
        assert result.sibling_tags == [LABEL]
        assert result.requires_verification is False
        assert result.qr_count == 3
        assert result.raw["SomeNewField"] == "ignored"
        assert transport.calls[0]["path"] == f"/retailid/v2/receive/{LABEL}"

    @pytest.mark.parametrize("value", [QR_A, "ZScU6dsbUk98nsJEAA"])
    def test_receive_by_qr_sends_short_code(self, value):
        client, transport, _ = make_client(ok(self.RECEIVE))
        client.receive_by_qr(LICENSE, value)
        assert transport.calls[0]["path"] == "/retailid/v2/receive/qr/ZScU6dsbUk98nsJEAA"

    def test_short_code_from_url(self):
        assert short_code_from_url(QR_A) == "ZScU6dsbUk98nsJEAA"
        assert short_code_from_url("HTTPS://D.1A4.COM/10NOIEYKAJDG6CF0EXGJL") == (
            "10NOIEYKAJDG6CF0EXGJL"
        )
        assert short_code_from_url("ZScU6dsbUk98nsJEAA") == "ZScU6dsbUk98nsJEAA"
        with pytest.raises(ValueError):
            short_code_from_url("https://1a4.com/")

    def test_associate(self):
        client, transport, _ = make_client(ok({"Added": 2}))
        client.associate(LICENSE, [Association(LABEL, [QR_A, QR_B])])
        call = transport.calls[0]
        assert call["method"] == "POST"
        assert call["path"] == "/retailid/v2/associate"
        assert call["json"] == [{"PackageLabel": LABEL, "QrUrls": [QR_A, QR_B]}]

    def test_associate_package_and_dict_input(self):
        client, transport, _ = make_client(ok(None), ok(None))
        client.associate_package(LICENSE, LABEL, [QR_A])
        client.associate(LICENSE, [{"PackageLabel": LABEL, "QrUrls": [QR_A]}])
        assert transport.calls[0]["json"] == transport.calls[1]["json"]

    def test_associate_limits_batch_size(self):
        client, _, _ = make_client()
        with pytest.raises(ValueError, match="no more than 10"):
            client.associate(LICENSE, [Association(LABEL, [QR_A])] * 11)
        with pytest.raises(ValueError):
            client.associate(LICENSE, [])

    def test_merge_sends_target_first(self):
        client, transport, _ = make_client(ok({"Ids": [1], "Warnings": None}))
        assert client.merge(LICENSE, LABEL, SOURCE_LABEL) == {"Ids": [1], "Warnings": None}
        call = transport.calls[0]
        assert call["path"] == "/retailid/v2/merge"
        assert call["json"] == {"packageLabels": [LABEL, SOURCE_LABEL]}

    def test_merge_rejects_same_label(self):
        client, _, _ = make_client()
        with pytest.raises(ValueError):
            client.merge(LICENSE, LABEL, LABEL)

    def test_merge_rejection_is_not_retried(self):
        client, transport, _ = make_client(ok({"Message": "Lab results differ"}, status=422))
        with pytest.raises(UnprocessableError) as exc:
            client.merge(LICENSE, LABEL, SOURCE_LABEL)
        assert exc.value.message == "Lab results differ"
        assert len(transport.calls) == 1


class TestSales:
    RECEIPT = {
        "SalesDateTime": "2026-10-28T12:00:00",
        "Transactions": [{"PackageLabel": LABEL, "QrCodes": [QR_A, QR_B]}],
    }

    def test_post_sales_receipts(self):
        client, transport, _ = make_client(ok({"Ids": [42], "Warnings": None}))
        assert client.post_sales_receipts(LICENSE, [self.RECEIPT]) == {"Ids": [42], "Warnings": None}
        call = transport.calls[0]
        assert call["path"] == "/sales/v2/receipts"
        assert call["json"] == [self.RECEIPT]

    @pytest.mark.parametrize(
        "endpoint,path",
        [
            ("deliveries", "/sales/v2/deliveries"),
            ("deliveries_retailer", "/sales/v2/deliveries/retailer"),
            ("deliveries_retailer_sale", "/sales/v2/deliveries/retailer/sale"),
        ],
    )
    def test_post_sales_delivery_endpoints(self, endpoint, path):
        client, transport, _ = make_client(ok({"Ids": [1]}))
        client.post_sales(LICENSE, [self.RECEIPT], endpoint=endpoint)
        assert transport.calls[0]["path"] == path

    def test_unknown_sales_endpoint(self):
        client, _, _ = make_client()
        with pytest.raises(ValueError):
            client.post_sales(LICENSE, [self.RECEIPT], endpoint="nope")


class TestCatalog:
    def test_iter_global_products_follows_pages(self):
        client, transport, _ = make_client(
            ok({"Data": [{"Id": 1}, {"Id": 2}], "TotalPages": 2, "PageNumber": 1}),
            ok({"Data": [{"Id": 3}], "TotalPages": 2, "PageNumber": 2}),
        )
        products = client.get_global_products(77, page_size=2)
        assert [p["Id"] for p in products] == [1, 2, 3]
        assert transport.calls[0]["query"] == {"brandId": "77", "pageNumber": "1", "pageSize": "2"}
        assert transport.calls[1]["query"]["pageNumber"] == "2"
        assert "licenseNumber" not in transport.calls[0]["query"]

    def test_get_global_product(self):
        client, transport, _ = make_client(ok({"Id": 5, "DisplayName": "Gummies"}))
        assert client.get_global_product(5)["DisplayName"] == "Gummies"
        assert transport.calls[0]["path"] == "/globalproducts/v2/5"


class TestErrorsAndRetries:
    def test_status_maps_to_error_class(self):
        client, _, _ = make_client(ok({"Message": "bad keys"}, status=401))
        with pytest.raises(AuthenticationError) as exc:
            client.get_facilities()
        assert exc.value.status_code == 401
        assert "vendor-key" not in str(exc.value)

    def test_not_found(self):
        client, _, _ = make_client(ok([{"message": "Package not found"}], status=404))
        with pytest.raises(NotFoundError, match="Package not found"):
            client.receive(LICENSE, LABEL)

    def test_429_waits_retry_after(self):
        client, transport, sleeps = make_client(
            ok(None, status=429, headers={"Retry-After": "7"}),
            ok({"IssuanceId": "abc"}),
        )
        assert client.generate(LICENSE, LABEL, 1).issuance_id == "abc"
        assert sleeps == [7.0]
        assert len(transport.calls) == 2

    def test_429_without_header_backs_off_increasingly(self):
        client, _, sleeps = make_client(
            ok(None, status=429), ok(None, status=429), ok([]), backoff_base=1.0
        )
        client.get_facilities()
        assert len(sleeps) == 2
        assert 1.0 <= sleeps[0] < 1.5
        assert 2.0 <= sleeps[1] < 2.5

    def test_429_gives_up_after_max_retries(self):
        client, transport, _ = make_client(
            *[ok(None, status=429) for _ in range(3)], max_retries=2
        )
        with pytest.raises(RateLimitError):
            client.get_facilities()
        assert len(transport.calls) == 3

    def test_get_retries_server_error(self):
        client, transport, _ = make_client(ok(None, status=502), ok({"Eaches": []}))
        client.receive(LICENSE, LABEL)
        assert len(transport.calls) == 2

    def test_write_does_not_retry_server_error(self):
        client, transport, _ = make_client(ok(None, status=500))
        with pytest.raises(ServerError):
            client.generate(LICENSE, LABEL, 1)
        assert len(transport.calls) == 1

    def test_write_timeout_is_not_retried(self):
        client, transport, _ = make_client(TimeoutError("timed out"))
        with pytest.raises(RetailIdTimeoutError) as exc:
            client.generate(LICENSE, LABEL, 1)
        assert exc.value.method == "POST"
        assert len(transport.calls) == 1

    def test_read_timeout_is_retried(self):
        client, transport, _ = make_client(
            urllib.error.URLError(socket.timeout("timed out")), ok({"Eaches": [QR_A]})
        )
        assert client.receive(LICENSE, LABEL).eaches == [QR_A]
        assert len(transport.calls) == 2

    def test_errors_module_maps_status(self):
        err = errors.error_for_status(403, {"Message": "no access"}, {}, method="GET", path="/x")
        assert isinstance(err, errors.PermissionDeniedError)
        assert err.message == "no access"
        assert isinstance(errors.error_for_status(503, None, {}), errors.ServerError)
        assert type(errors.error_for_status(418, "teapot", {})) is errors.RetailIdApiError
        limited = errors.error_for_status(429, None, _headers({"retry-after": "3"}))
        assert isinstance(limited, RateLimitError)
        assert limited.retry_after == 3.0


class _Server(BaseHTTPRequestHandler):
    """Local HTTP server for an end-to-end check through a real socket."""

    seen = []
    replies = []

    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.seen.append(
            {
                "method": self.command,
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": self.rfile.read(length) if length else b"",
            }
        )
        status, headers, body = self.replies.pop(0)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _reply

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    _Server.seen = []
    _Server.replies = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Server)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


class TestRealHttp:
    def test_round_trip_through_urllib(self, server):
        _Server.replies = [
            (429, {"Retry-After": "0"}, b""),
            (200, {"Content-Type": "application/json"}, b'{"IssuanceId": "abc"}'),
        ]
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        sleeps = []
        with RetailIdClient("vendor-key", "user-key", base_url=base_url, sleep=sleeps.append) as c:
            assert c.generate(LICENSE, LABEL, 2).issuance_id == "abc"
        assert sleeps == [0.0]
        expected = "Basic " + base64.b64encode(b"vendor-key:user-key").decode()
        first = _Server.seen[0]
        assert first["method"] == "POST"
        assert first["path"] == f"/retailid/v2/generate?licenseNumber={LICENSE}"
        assert first["authorization"] == expected
        assert json.loads(first["body"]) == {"PackageLabel": LABEL, "Quantity": 2}

    def test_error_body_is_decoded(self, server):
        _Server.replies = [(404, {}, b'{"Message": "Package not found"}')]
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        client = RetailIdClient("v", "u", base_url=base_url)
        with pytest.raises(NotFoundError, match="Package not found"):
            client.receive(LICENSE, LABEL)
