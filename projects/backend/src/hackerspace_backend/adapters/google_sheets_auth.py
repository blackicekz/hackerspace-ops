from pathlib import Path

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials


class GoogleServiceAccountToken:
    def __init__(self, key_file: Path, scope: str) -> None:
        self._credentials = Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
            str(key_file), scopes=[scope]
        )
        self._request = Request()

    def __call__(self) -> str:
        try:
            if not self._credentials.valid:
                self._credentials.refresh(self._request)
        except GoogleAuthError as error:
            raise OSError(f"Google credential refresh failed ({type(error).__name__})") from None
        token = self._credentials.token
        if not isinstance(token, str) or not token:
            raise OSError("Google service account did not return an access token")
        return token


class GoogleSheetsToken(GoogleServiceAccountToken):
    def __init__(self, key_file: Path, *, read_only: bool = False) -> None:
        scope = "https://www.googleapis.com/auth/spreadsheets"
        if read_only:
            scope += ".readonly"
        super().__init__(key_file, scope)
