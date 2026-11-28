import hashlib
import json
import os
import random
import re
from pathlib import Path
import requests
from ddgs import DDGS

OUTPUT_ROOT = Path(".")
MIN_BYTES = 800
MAX_BYTES = 5 * 1024 * 1024
MAX_NEW_PER_RUN = 10

OPENROUTER_API_KEY = os.environ["OPENROUTER_API_KEY"]
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "qwen/qwen3-coder:free")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")

WEB_QUERIES = [
    '"This file was protected" "return(function(" site:pastebin.com',
    '"This file was obfuscated" site:pastebin.com',
    '"obfuscated using" "local " site:raw.githubusercontent.com',
    '"obfuscator" "bit32" "string.char" site:pastebin.com',
    '"return(function(" "string.byte" site:gist.github.com',
    '"VM" "bytecode" "return(function(" site:pastebin.com',
]

GITHUB_QUERIES = [
    '"This file was protected" language:lua',
    '"This file was obfuscated" language:lua',
    '"return(function(" "string.byte" language:lua',
    '"obfuscated using" "local " language:lua',
    '"obfuscator" "bit32" language:lua',
    '"return(function(" "bit32.bxor" language:luau',
]

HTTPGET_RE = re.compile(r"""https?://[^\s"'`)\]]+""")


def to_raw_url(url: str) -> str:
    m = re.match(r"https?://pastebin\.com/(?:raw/)?([A-Za-z0-9]+)$", url)
    if m:
        return f"https://pastebin.com/raw/{m.group(1)}"

    if "github.com/" in url and "/blob/" in url:
        return url.replace("github.com/", "raw.githubusercontent.com/").replace("/blob/", "/")

    if "gist.github.com/" in url and "/raw" not in url:
        return url.rstrip("/") + "/raw"

    return url


def existing_hashes() -> set[str]:
    hashes = set()
    for root, dirs, files in os.walk("."):
        dirs[:] = [d for d in dirs if d not in {".git", ".github"}]
        for f in files:
            if f.endswith((".lua", ".luau", ".txt")):
                try:
                    hashes.add(hashlib.sha256((Path(root) / f).read_bytes()).hexdigest())
                except OSError:
                    pass
    return hashes


def existing_folders() -> list[str]:
    return sorted(
        p.name for p in OUTPUT_ROOT.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def looks_like_lua(content: bytes) -> bool:
    head = content[:400].lower()
    if any(tok in head for tok in (b"<!doctype", b"<html", b"just a moment", b"access denied", b"404 not found")):
        return False
    text = content.decode("utf-8", errors="ignore")
    return any(k in text for k in ("function(", "local ", "return(", "loadstring"))


def fetch_web_candidates(session: requests.Session) -> list[tuple[str, bytes]]:
    candidates = []
    queries = random.sample(WEB_QUERIES, k=2)

    with DDGS() as ddgs:
        for q in queries:
            try:
                results = ddgs.text(q, max_results=10) or []
            except Exception:
                continue

            for r in results:
                raw_url = to_raw_url(r.get("href", ""))
                if not raw_url:
                    continue
                try:
                    resp = session.get(raw_url, timeout=10)
                    if resp.status_code == 200 and MIN_BYTES <= len(resp.content) <= MAX_BYTES:
                        candidates.append((raw_url, resp.content))
                except requests.RequestException:
                    continue

    return candidates


def fetch_scriptblox_candidates(session: requests.Session) -> list[tuple[str, bytes]]:
    candidates = []
    pages = random.sample(range(1, 6), k=2)

    for page in pages:
        try:
            resp = session.get(
                f"https://scriptblox.com/api/script/fetch?page={page}",
                timeout=15,
            )
            if resp.status_code != 200:
                continue
            scripts = resp.json().get("result", {}).get("scripts", [])
        except Exception:
            continue

        for item in scripts:
            code = (item.get("script") or "").strip()
            if not code:
                continue

            raw_bytes = code.encode("utf-8", errors="ignore")
            if len(raw_bytes) >= MIN_BYTES:
                candidates.append((f"scriptblox:{item.get('slug', 'unknown')}", raw_bytes))
                continue

            for u in HTTPGET_RE.findall(code)[:2]:
                raw_url = to_raw_url(u)
                try:
                    r = session.get(raw_url, timeout=10)
                    if r.status_code == 200 and MIN_BYTES <= len(r.content) <= MAX_BYTES:
                        candidates.append((raw_url, r.content))
                except requests.RequestException:
                    continue

    return candidates


def fetch_github_candidates(session: requests.Session) -> list[tuple[str, bytes]]:
    candidates = []
    headers = {"Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"

    for q in random.sample(GITHUB_QUERIES, k=2):
        try:
            resp = session.get(
                "https://api.github.com/search/code",
                headers=headers,
                params={"q": q, "per_page": 15, "page": random.randint(1, 3)},
                timeout=15,
            )
            if resp.status_code != 200:
                continue
            items = resp.json().get("items", [])
        except Exception:
            continue

        for item in items:
            raw_url = to_raw_url(item.get("html_url", ""))
            if not raw_url:
                continue
            try:
                r = session.get(raw_url, timeout=10)
                if r.status_code == 200 and MIN_BYTES <= len(r.content) <= MAX_BYTES:
                    candidates.append((raw_url, r.content))
            except requests.RequestException:
                continue

    return candidates


def classify_with_ai(session: requests.Session, text: str, folders: list[str]) -> dict | None:
    snippet = text[:2500] + ("\n...\n" + text[-500:] if len(text) > 3000 else "")
    folder_list = ", ".join(folders) if folders else "None"
    prompt = (
        "You are a Lua/Luau reverse engineer. Analyze this script snippet and determine:\n"
        "1. Is it a genuine, complete obfuscated Lua/Luau script (not a plain script, deobfuscator, loader-only stub, or broken HTML)?\n"
        "2. What obfuscator created it?\n"
        f"Existing repository folders: [{folder_list}]\n"
        "If it matches an existing folder, return that exact folder name. Otherwise, invent a clean new folder name.\n\n"
        'Respond ONLY with raw JSON: {"valid": true/false, "obfuscator": "FolderName", "confidence": "high/medium/low"}\n\n'
        f"SCRIPT:\n{snippet}"
    )

    try:
        resp = session.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": OPENROUTER_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
            },
            timeout=30,
        )
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"].strip()
        match = re.search(r"\{.*\}", content, re.S)
        if not match:
            return None
        return json.loads(match.group(0))
    except Exception as e:
        print(f"AI classification error: {e}")
        return None


def sanitize_folder(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]+", "", name.strip()).strip(" ._")
    return cleaned[:40] or "Unknown"


def main() -> None:
    seen = existing_hashes()
    folders = existing_folders()
    added = 0
    session = requests.Session()
    session.headers.update({"User-Agent": "Mozilla/5.0"})

    candidates = (
        fetch_web_candidates(session)
        + fetch_scriptblox_candidates(session)
        + fetch_github_candidates(session)
    )
    random.shuffle(candidates)

    for source, data in candidates:
        if added >= MAX_NEW_PER_RUN:
            break

        digest = hashlib.sha256(data).hexdigest()
        if digest in seen or not looks_like_lua(data):
            continue

        text = data.decode("utf-8", errors="ignore")
        verdict = classify_with_ai(session, text, folders)
        if not verdict or not verdict.get("valid") or verdict.get("confidence") == "low":
            continue

        obf_folder = sanitize_folder(str(verdict.get("obfuscator", "Unknown")))
        if obf_folder not in folders:
            folders.append(obf_folder)

        out_dir = OUTPUT_ROOT / obf_folder
        out_dir.mkdir(parents=True, exist_ok=True)

        dest = out_dir / f"{digest[:12]}.lua"
        dest.write_bytes(data)
        seen.add(digest)
        added += 1
        print(f"Added {dest} from {source}")

    print(f"Total new unique samples added: {added}")


if __name__ == "__main__":
    main()