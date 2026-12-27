import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TEMPLATE = Path(_REPO_ROOT) / "templates" / "index.html"


def _extract_js_function(name):
    text = _TEMPLATE.read_text(encoding="utf-8")
    match = re.search(rf"function {re.escape(name)}\([^)]*\)\s*\{{.*?\n    \}}", text, re.S)
    if not match:
        raise AssertionError(f"JS function {name} not found in template")
    return match.group(0)


class UrlHelperTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for JS helper test")
    def test_split_concatenated_urls(self):
        fn = _extract_js_function("splitConcatenatedUrls")
        cases = {
            "rutube_two_links": "https://rutube.ru/video/aaahttps://rutube.ru/video/bbb",
            "slash_separator": "https://rutube.ru/video/aaa/https://rutube.ru/video/bbb",
            "query_url_param": "https://example.com/redirect?url=https://target.example/path",
            "query_amp_param": "https://example.com/redirect?x=1&next=https://target.example/path",
            "plain_single": "https://rutube.ru/video/aaa",
        }
        script = (
            fn
            + "\nconst cases = JSON.parse(process.argv[1]);\n"
            + "const out = {};\n"
            + "for (const [k, v] of Object.entries(cases)) out[k] = splitConcatenatedUrls(v);\n"
            + "console.log(JSON.stringify(out));\n"
        )
        proc = subprocess.run(
            ["node", "-e", script, json.dumps(cases)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(
            out["rutube_two_links"],
            "https://rutube.ru/video/aaa\nhttps://rutube.ru/video/bbb",
        )
        self.assertEqual(
            out["slash_separator"],
            "https://rutube.ru/video/aaa/\nhttps://rutube.ru/video/bbb",
        )
        self.assertEqual(
            out["query_url_param"],
            "https://example.com/redirect?url=https://target.example/path",
        )
        self.assertEqual(
            out["query_amp_param"],
            "https://example.com/redirect?x=1&next=https://target.example/path",
        )
        self.assertEqual(out["plain_single"], "https://rutube.ru/video/aaa")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for JS helper test")
    def test_parse_urls_uses_splitter(self):
        split_fn = _extract_js_function("splitConcatenatedUrls")
        parse_fn = _extract_js_function("parseUrls")
        script = split_fn + "\n" + parse_fn + "\n" + (
            "const text = 'https://rutube.ru/video/aaahttps://rutube.ru/video/bbb';"
            "console.log(JSON.stringify(parseUrls(text)));"
        )
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout),
            ["https://rutube.ru/video/aaa", "https://rutube.ru/video/bbb"],
        )


if __name__ == "__main__":
    unittest.main()
