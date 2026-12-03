import json
import logging
import os
import time
from collections.abc import Callable
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from hackerspace_agent.budget_trace import trace

_CODEX_URL = "https://chatgpt.com/backend-api/codex/responses"
_TOKEN_URL = "https://auth.openai.com/oauth/token"
_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class CodexOAuth:
    def __init__(
        self,
        cache: Path,
        account_id: str,
        *,
        open_request: Callable[..., Any] | None = None,
    ) -> None:
        self._cache = cache
        self._account = account_id
        self._open = open_request or build_opener(_NoRedirect()).open

    def _access(self) -> str:
        lock = self._cache.with_suffix(self._cache.suffix + ".lock")
        with lock.open("a") as lock_file:
            flock(lock_file.fileno(), LOCK_EX)
            values = json.loads(self._cache.read_text(encoding="utf-8"))
            if values["account_id"] != self._account:
                raise ValueError("Codex account differs from configured account")
            if values["expires"] - int(time.time() * 1000) < 60_000:
                trace("codex.oauth_refresh.start")
                values = self._refresh(values["refresh"])
                trace("codex.oauth_refresh.complete")
            token = values["access"]
            if not isinstance(token, str) or not token or "\n" in token or "\r" in token:
                raise ValueError("invalid Codex access token")
            return token

    def _refresh(self, refresh: str) -> dict[str, Any]:
        request = Request(
            _TOKEN_URL,
            data=urlencode(
                {"grant_type": "refresh_token", "client_id": _CLIENT_ID, "refresh_token": refresh}
            ).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with self._open(request, timeout=20) as response:
            result = json.load(response)
        values = {
            "access": result["access_token"],
            "refresh": result["refresh_token"],
            "expires": int(time.time() * 1000) + int(result["expires_in"]) * 1000,
            "account_id": self._account,
        }
        with NamedTemporaryFile(mode="w", dir=self._cache.parent, delete=False) as output:
            temp = Path(output.name)
            try:
                json.dump(values, output)
                output.flush()
                os.fsync(output.fileno())
                os.replace(temp, self._cache)
            finally:
                temp.unlink(missing_ok=True)
        return values

    def respond(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._respond(payload)
        except HTTPError as error:
            trace("codex.http_error", level=logging.ERROR, status=error.code)
            raise ValueError("Codex OAuth request failed") from None
        except (OSError, ValueError, TypeError, KeyError) as error:
            trace("codex.error", level=logging.ERROR, error=error)
            raise ValueError("Codex OAuth request failed") from None

    def _respond(self, payload: dict[str, Any]) -> dict[str, Any]:
        request = Request(
            _CODEX_URL,
            data=json.dumps({**payload, "store": False, "stream": True}).encode(),
            headers={
                "Authorization": f"Bearer {self._access()}",
                "ChatGPT-Account-ID": self._account,
                "OpenAI-Beta": "responses=experimental",
                "Originator": "hackerspace-ops",
                "Accept": "text/event-stream",
                "Content-Type": "application/json",
            },
        )
        with self._open(request, timeout=60) as response:
            data_lines: list[bytes] = []
            for line in response:
                if line.startswith(b"data:"):
                    data_lines.append(line[5:].strip())
                elif not line.strip() and data_lines:
                    event = json.loads(b"\n".join(data_lines))
                    data_lines.clear()
                    event_type = event.get("type")
                    if event_type == "response.completed":
                        result = event["response"]
                        if isinstance(result, dict):
                            return result
                        break
                    if event_type in {"response.failed", "response.incomplete", "error"}:
                        trace("codex.stream_error", level=logging.ERROR, kind=event_type)
                        break
        raise ValueError("Codex stream did not finish")
