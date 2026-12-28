# Copyright 2010 New Relic, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Mock Bedrock AgentCore backend for InvokeHarness.

Responses are synthesized from the InvokeHarness service model rather than recorded from the real backend.
"""

import json

from external_botocore._mock_bedrock_encoding_utils import crc, encode_headers, int_to_escaped_bytes
from testing_support.mock_external_http_server import MockExternalHTTPServer


def encode_event(event_type, body, message_type="event"):
    """Encode a single JSON event into the AWS event stream binary format."""
    type_header = ":exception-type" if message_type == "exception" else ":event-type"
    headers = encode_headers(
        {type_header: event_type, ":content-type": "application/json", ":message-type": message_type}
    )
    body = json.dumps(body, separators=(",", ":")).encode("utf-8")

    prelude = int_to_escaped_bytes(16 + len(headers) + len(body), 4) + int_to_escaped_bytes(len(headers), 4)
    message = prelude + crc(prelude) + headers + body
    return message + crc(message)


STREAM_HEADERS = {"Content-Type": "application/vnd.amazon.eventstream"}

STREAMED_RESPONSES = {
    # An agent loop with one tool call: the assistant requests a tool, the harness returns the tool result,
    # and the assistant then produces a final answer.
    "What is 212 degrees Fahrenheit converted to Celsius?": [
        {**STREAM_HEADERS, "x-amzn-RequestId": "a1b2c3d4-0000-4000-8000-000000000001"},
        200,
        [
            ("messageStart", {"role": "assistant"}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Let me convert "}}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "that for you."}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            (
                "contentBlockStart",
                {
                    "contentBlockIndex": 1,
                    "start": {"toolUse": {"toolUseId": "tooluse_1", "name": "convert_temperature", "type": "tool_use"}},
                },
            ),
            ("contentBlockDelta", {"contentBlockIndex": 1, "delta": {"toolUse": {"input": '{"fahrenheit": 212}'}}}),
            ("contentBlockStop", {"contentBlockIndex": 1}),
            ("messageStop", {"stopReason": "tool_use"}),
            ("messageStart", {"role": "user"}),
            (
                "contentBlockStart",
                {"contentBlockIndex": 0, "start": {"toolResult": {"toolUseId": "tooluse_1", "status": "success"}}},
            ),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"toolResult": [{"text": "100"}]}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "tool_result"}),
            ("messageStart", {"role": "assistant"}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "212 degrees Fahrenheit "}}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "is 100 degrees Celsius."}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "end_turn"}),
            (
                "metadata",
                {"usage": {"inputTokens": 52, "outputTokens": 24, "totalTokens": 76}, "metrics": {"latencyMs": 1234}},
            ),
        ],
    ],
    # An assistant iteration that only requests a tool, with no text, before the final answer.
    "Tool call without text.": [
        {**STREAM_HEADERS, "x-amzn-RequestId": "a1b2c3d4-0000-4000-8000-000000000002"},
        200,
        [
            ("messageStart", {"role": "assistant"}),
            (
                "contentBlockStart",
                {
                    "contentBlockIndex": 0,
                    "start": {"toolUse": {"toolUseId": "tooluse_2", "name": "lookup", "type": "tool_use"}},
                },
            ),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"toolUse": {"input": "{}"}}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "tool_use"}),
            ("messageStart", {"role": "assistant"}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Done."}}),
            ("contentBlockStop", {"contentBlockIndex": 0}),
            ("messageStop", {"stopReason": "end_turn"}),
            (
                "metadata",
                {"usage": {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}, "metrics": {"latencyMs": 100}},
            ),
        ],
    ],
    # The harness fails partway through the stream.
    "Stream error.": [
        {**STREAM_HEADERS, "x-amzn-RequestId": "a1b2c3d4-0000-4000-8000-000000000003"},
        200,
        [
            ("messageStart", {"role": "assistant"}),
            ("contentBlockDelta", {"contentBlockIndex": 0, "delta": {"text": "Working on it"}}),
            ("internalServerException", {"message": "The harness encountered an internal error."}, "exception"),
        ],
    ],
}

RESPONSES = {
    "Invalid Token": [
        {
            "Content-Type": "application/json",
            "x-amzn-RequestId": "a1b2c3d4-0000-4000-8000-000000000004",
            "x-amzn-ErrorType": "UnrecognizedClientException:http://internal.amazon.com/coral/com.amazon.coral.service/",
        },
        403,
        {"message": "The security token included in the request is invalid."},
    ],
    "Harness does not exist.": [
        {
            "Content-Type": "application/json",
            "x-amzn-RequestId": "a1b2c3d4-0000-4000-8000-000000000005",
            "x-amzn-ErrorType": "ResourceNotFoundException:http://internal.amazon.com/coral/com.amazon.bedrock.agentcore/",
        },
        404,
        {"message": "The specified harness does not exist."},
    ],
}


def simple_get(self):
    content_len = int(self.headers.get("content-length"))
    body = self.rfile.read(content_len).decode("utf-8")
    try:
        content = json.loads(body)
    except Exception:
        content = body

    prompt = extract_shortened_prompt_harness(content)
    if not self.path.startswith("/harnesses/invoke") or not prompt:
        self.send_response(500)
        self.end_headers()
        self.wfile.write(b"Could not parse prompt.")
        return

    stream = True
    headers, status_code, response = ({}, 0, None)
    for k, v in STREAMED_RESPONSES.items():
        if prompt.startswith(k):
            headers, status_code, response = v
            break
    else:
        for k, v in RESPONSES.items():
            if prompt.startswith(k):
                headers, status_code, response = v
                stream = False  # Errors are returned immediately instead of in a stream
                break

    if response is None:
        self.send_response(500)
        self.end_headers()
        self.wfile.write(f"Unknown Prompt:\n{prompt}".encode())
        return

    self.send_response(status_code)
    for k, v in headers.items():
        self.send_header(k, v)
    self.end_headers()

    if stream:
        for event in response:
            self.wfile.write(encode_event(*event))
    else:
        self.wfile.write(json.dumps(response).encode("utf-8"))


def extract_shortened_prompt_harness(content):
    try:
        prompt = content["messages"][0]["content"][0]["text"]
        prompt = prompt.lstrip().split("\n")[0]
    except Exception:
        prompt = ""
    return prompt


class MockExternalBedrockAgentCoreHarnessServer(MockExternalHTTPServer):
    # To use this class in a test one needs to start and stop this server
    # before and after making requests to the test app that makes the external
    # calls.

    def __init__(self, handler=simple_get, port=None, *args, **kwargs):
        super().__init__(handler=handler, port=port, *args, **kwargs)  # noqa: B026
