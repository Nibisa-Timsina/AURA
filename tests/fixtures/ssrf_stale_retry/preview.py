import httpx


def fetch_preview(address, retries=3):
    result = {"body": None, "error": "unavailable"}
    for attempt in range(retries):
        try:
            response = httpx.get(address, timeout=5)
            if response.status_code == 200:
                result["body"] = response.text
                return result
            result["error"] = f"status {response.status_code}"
        except httpx.HTTPError as exc:
            result["error"] = str(exc)
    return result
