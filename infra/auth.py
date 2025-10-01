import os, threading, time, logging, requests
from typing import Optional
from core.utils import iso_z

log = logging.getLogger("infra.auth")

class TokenProvider:
    def __init__(self, base_url: str, username: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.api_key = api_key
        self._token: Optional[str] = None
        self._lock = threading.Lock()
        self._stop = False
        self._refresh_thread = None

    @property
    def token(self) -> str:
        with self._lock:
            if not self._token:
                raise RuntimeError("Token not ready")
            return self._token

    def headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    def login_key(self):
        url = f"{self.base_url}/api/Auth/loginKey"
        payload = {"userName": self.username, "apiKey": self.api_key}
        r = requests.post(url, json=payload, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"loginKey http={r.status_code} body={r.text}")
        data = r.json()
        if not data.get("success", False):
            raise RuntimeError(f"loginKey failed: {data}")
        with self._lock:
            self._token = data["token"]
        log.info("[AUTH] loginKey success (%s)", self.username)

    def validate_loop(self):
        # refresh token roughly every 23 hours
        while not self._stop:
            time.sleep(23 * 3600)
            if self._stop:
                break
            try:
                url = f"{self.base_url}/api/Auth/validate"
                r = requests.post(url, headers=self.headers(), timeout=15)
                if r.status_code == 200 and r.json().get("success", False):
                    new_token = r.json().get("newToken")
                    if new_token:
                        with self._lock:
                            self._token = new_token
                        log.info("[AUTH] token rotated at %s", iso_z())
                else:
                    log.warning("[AUTH] validate failed http=%s body=%s", r.status_code, r.text)
            except Exception as e:
                log.exception("[AUTH] validate error: %s", e)

    def start(self):
        self.login_key()
        self._refresh_thread = threading.Thread(target=self.validate_loop, daemon=True)
        self._refresh_thread.start()

    def stop(self):
        self._stop = True
        if self._refresh_thread:
            self._refresh_thread.join(timeout=2)
