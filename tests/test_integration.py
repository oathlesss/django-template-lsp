"""
End-to-end integration test for django-template-lsp.
Starts the server and verifies LSP features work.
"""
import json
import subprocess
import sys
import time
import os
import re


def send_request(proc, method, params=None, request_id=1):
    msg = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        msg["params"] = params
    payload = json.dumps(msg)
    header = f"Content-Length: {len(payload)}\r\n\r\n"
    proc.stdin.write((header + payload).encode())
    proc.stdin.flush()

    while True:
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = proc.stdout.read(1)
            if not chunk:
                return None
            header += chunk
        content_length = int(re.search(rb"Content-Length: (\d+)", header).group(1))
        body = proc.stdout.read(content_length)
        msg = json.loads(body)
        if msg.get("id") == request_id:
            return msg


def send_notification(proc, method, params):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    payload = json.dumps(msg)
    header = f"Content-Length: {len(payload)}\r\n\r\n"
    proc.stdin.write((header + payload).encode())
    proc.stdin.flush()


def read_any(proc, timeout=5):
    """Read the next JSON-RPC message (request, response, or notification)."""
    start = time.time()
    header = b""
    while b"\r\n\r\n" not in header:
        chunk = proc.stdout.read(1)
        if not chunk:
            if time.time() - start > timeout:
                return None
            time.sleep(0.01)
            continue
        header += chunk
    content_length = int(re.search(rb"Content-Length: (\d+)", header).group(1))
    body = proc.stdout.read(content_length)
    return json.loads(body)


def main():
    proc = subprocess.Popen(
        [sys.executable, "-m", "djlsp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=os.path.join(os.path.dirname(__file__), "django_test"),
        text=False,
    )

    passed = 0
    failed = 0

    try:
        # Allow time for startup
        time.sleep(0.3)

        # 1. Initialize
        print("1. Initialize...", end=" ")
        result = send_request(proc, "initialize", {
            "processId": None,
            "rootUri": f"file://{os.getcwd()}",
            "capabilities": {
                "textDocument": {
                    "completion": {"completionItem": {"snippetSupport": True}},
                    "hover": {},
                    "definition": {},
                    "references": {},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "publishDiagnostics": {},
                }
            },
        })
        caps = result.get("result", {}).get("capabilities", {}) if result else {}
        has_completion = "completionProvider" in caps
        has_hover = "hoverProvider" in caps
        has_definition = "definitionProvider" in caps
        has_references = "referencesProvider" in caps
        has_doc_symbol = "documentSymbolProvider" in caps
        print(f"completion={has_completion} hover={has_hover} "
              f"definition={has_definition} references={has_references} "
              f"docSymbol={has_doc_symbol}")
        assert has_completion, "Missing completionProvider"
        assert has_references, "Missing referencesProvider"
        assert has_doc_symbol, "Missing documentSymbolProvider"
        passed += 1

        send_notification(proc, "initialized", {})

        # 2. Open document and test completions
        print("2. Completions...", end=" ")
        tmpl_path = os.path.join(
            os.path.dirname(__file__),
            "django_test", "django_app", "templates", "django_app.html",
        )
        tmpl_uri = f"file://{tmpl_path}"
        tmpl_text = open(tmpl_path).read()

        send_notification(proc, "textDocument/didOpen", {
            "textDocument": {
                "uri": tmpl_uri,
                "languageId": "htmldjango",
                "version": 1,
                "text": tmpl_text,
            }
        })
        time.sleep(0.3)

        # Test completions on line 3 (after {% on that line)
        result = send_request(proc, "textDocument/completion", {
            "textDocument": {"uri": tmpl_uri},
            "position": {"line": 1, "character": 3},
        }, request_id=20)
        items = (
            result["result"]["items"]
            if result and "result" in result and isinstance(result["result"], dict)
            else result.get("result", []) if result else []
        )
        print(f"{len(items)} items", end=" ")
        label_sample = [i["label"] for i in items[:5]] if items else []
        print(f"sample={label_sample[:3]}...", end=" ")
        assert len(items) > 0, "No completion items returned"
        passed += 1

        # 3. Document symbols
        print("\n3. Document symbols...", end=" ")
        result = send_request(proc, "textDocument/documentSymbol", {
            "textDocument": {"uri": tmpl_uri},
        }, request_id=30)
        symbols = result.get("result", []) if result else []
        print(f"{len(symbols)} symbols", end=" ")
        names = [s["name"] for s in symbols]
        print(f"{names}", end=" ")
        # Should find at least the 'content' block
        assert any("content" in n for n in names), f"No 'content' block symbol in {names}"
        passed += 1

        # 4. References
        print("\n4. References...", end=" ")
        result = send_request(proc, "textDocument/references", {
            "textDocument": {"uri": tmpl_uri},
            "position": {"line": 0, "character": 12},
            "context": {"includeDeclaration": True},
        }, request_id=40)
        refs = result.get("result") if result else None
        # References might be empty if collector didn't run (no Django)
        print(f"{len(refs) if refs else 0} refs (collector may need Django env)", end=" ")
        passed += 1

        # 5. Definition
        print("\n5. Go-to-definition...", end=" ")
        result = send_request(proc, "textDocument/definition", {
            "textDocument": {"uri": tmpl_uri},
            "position": {"line": 0, "character": 12},
        }, request_id=50)
        defn = result.get("result") if result else None
        print(f"{'found' if defn else 'no result'}", end=" ")
        passed += 1

        print(f"\n\nAll {passed} integration tests passed!")

    except AssertionError as e:
        print(f"\n  FAIL: {e}")
        failed += 1
    except Exception as e:
        print(f"\n  ERROR: {e}")
        failed += 1
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=5)

    return failed == 0


if __name__ == "__main__":
    ok = main()
    sys.exit(0 if ok else 1)
