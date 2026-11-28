"""Benchmark model lokal untuk HAFS (Fase 0). Hanya stdlib.

Mengukur pada endpoint OpenAI-compatible (vLLM / llama.cpp / Ollama):
  1. akurasi tool call (nama tool benar + argumen sesuai) pada kasus kecil
  2. kecepatan decoding (tokens/detik) satu request
  3. throughput pada N request bersamaan

Contoh:
  python bench/bench_model.py --base-url http://localhost:8000/v1 --model qwen --concurrency 8
"""
import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "Baca isi file.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "grep", "description": "Cari pola teks di direktori.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}, "dir": {"type": "string"}},
            "required": ["pattern"]}}},
    {"type": "function", "function": {
        "name": "list_dir", "description": "Daftar isi direktori.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}},
]

# (prompt, tool yang diharapkan, argumen yang harus sama persis)
CASES = [
    ("Tampilkan isi file src/main.py", "read_file", {"path": "src/main.py"}),
    ("Cari kata TODO di folder src", "grep", {"pattern": "TODO", "dir": "src"}),
    ("File apa saja yang ada di folder tests?", "list_dir", {"path": "tests"}),
    ("Buka README.md", "read_file", {"path": "README.md"}),
    ("grep 'import os' di lib", "grep", {"pattern": "import os", "dir": "lib"}),
    ("ls docs", "list_dir", {"path": "docs"}),
]


def chat(base_url, model, prompt, tools=None, max_tokens=256, api_key="x"):
    body = {"model": model, "max_tokens": max_tokens, "temperature": 0,
            "messages": [{"role": "user", "content": prompt}]}
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(
        f"{base_url}/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=300) as r:
        data = json.load(r)
    return data, time.perf_counter() - t0


def check_case(args, case):
    prompt, want_name, want_args = case
    try:
        data, _ = chat(args.base_url, args.model, prompt, TOOLS, api_key=args.api_key)
        calls = data["choices"][0]["message"].get("tool_calls") or []
        if not calls:
            return "no_tool_call"
        fn = calls[0]["function"]
        if fn["name"] != want_name:
            return "wrong_tool"
        got = json.loads(fn["arguments"])
        return "ok" if all(got.get(k) == v for k, v in want_args.items()) else "wrong_args"
    except json.JSONDecodeError:
        return "bad_json"
    except Exception as e:  # jaringan/HTTP: laporkan, jangan sembunyikan
        return f"error:{type(e).__name__}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default="x")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--repeat", type=int, default=3, help="ulang tiap kasus tool call")
    args = ap.parse_args()

    # 1. akurasi tool call
    results = {}
    cases = CASES * args.repeat
    for c in cases:
        r = check_case(args, c)
        results[r] = results.get(r, 0) + 1
    ok = results.get("ok", 0)
    print(f"tool call: {ok}/{len(cases)} benar  rincian={results}")

    # 2. tokens/detik single
    data, dt = chat(args.base_url, args.model, "Jelaskan apa itu agent loop.",
                    max_tokens=200, api_key=args.api_key)
    n = data["usage"]["completion_tokens"]
    print(f"single: {n} token / {dt:.2f}s = {n/dt:.1f} tok/s")

    # 3. throughput konkuren
    def one(_):
        d, t = chat(args.base_url, args.model, "Jelaskan apa itu agent loop.",
                    max_tokens=200, api_key=args.api_key)
        return d["usage"]["completion_tokens"], t

    t0 = time.perf_counter()
    with ThreadPoolExecutor(args.concurrency) as ex:
        out = list(ex.map(one, range(args.concurrency)))
    wall = time.perf_counter() - t0
    total = sum(o[0] for o in out)
    print(f"konkuren x{args.concurrency}: {total} token / {wall:.2f}s = {total/wall:.1f} tok/s agregat, "
          f"latensi maks {max(o[1] for o in out):.2f}s")


if __name__ == "__main__":
    main()
