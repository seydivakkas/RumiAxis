import json
import httpx

from rumiaxis.llm.ollama_client import OllamaClient


def test_ollama_parses_dict_and_json_string_tool_arguments():
    def handler(request: httpx.Request) -> httpx.Response:
        body = {
            "message": {
                "content": "",
                "tool_calls": [
                    {"function": {"name": "calculator", "arguments": {"expression": "2+2"}}},
                    {"function": {"name": "write_file", "arguments": json.dumps({"path": "a.txt", "content": "4"})}},
                ],
            },
            "prompt_eval_count": 42,
            "eval_count": 11,
        }
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(handler)
    client = OllamaClient(http_client=httpx.Client(transport=transport))
    resp = client.chat([{"role": "user", "content": "test"}])

    assert resp.prompt_tokens == 42
    assert resp.completion_tokens == 11
    assert len(resp.tool_calls) == 2
    assert resp.tool_calls[0].arguments == {"expression": "2+2"}
    assert resp.tool_calls[1].arguments == {"path": "a.txt", "content": "4"}
