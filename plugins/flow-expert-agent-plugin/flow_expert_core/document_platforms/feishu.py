"""Feishu/Lark document-platform authorization and ownership module."""
from __future__ import annotations
import dataclasses, datetime, hashlib, http.server, json, os, secrets, threading, time
import urllib.error, urllib.parse, urllib.request, webbrowser
from pathlib import Path
from typing import Any, Callable, Mapping

from ..feishu_online import FeishuConfig, FeishuOnlineError, load_env_file

DEFAULT_AUTH_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
DEFAULT_TOKEN_URL = "https://open.feishu.cn/open-apis/authen/v2/oauth/token"
DEFAULT_USERINFO_URL = "https://open.feishu.cn/open-apis/authen/v1/user_info"
DEFAULT_SCOPE = "offline_access docx:document drive:drive sheets:spreadsheet"
DEFAULT_REDIRECT = "http://127.0.0.1:8765/oauth/feishu/callback"


def _digest(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:12] if s else ""


def _atomic_private(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(dict(data), ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


class FeishuDocumentPlatform:
    name = "feishu"

    def __init__(self, *, env_file: str | Path | None = None,
                 store_path: str | Path | None = None,
                 redirect_uri: str | None = None, scope: str | None = None,
                 auth_url: str | None = None, token_url: str | None = None,
                 userinfo_url: str | None = None,
                 transport: Callable[..., Mapping[str, Any]] | None = None,
                 open_browser: Callable[[str], Any] | None = None,
                 env: Mapping[str, str] | None = None) -> None:
        self.env_file = Path(env_file).expanduser() if env_file else None
        vals = dict(env or {})
        if self.env_file and self.env_file.is_file():
            vals = {**load_env_file(self.env_file), **vals}
        self.configured_user_open_id = str(vals.get("FEISHU_OWNER_OPEN_ID") or "").strip()
        self.app_id = str(vals.get("FEISHU_APP_ID") or "").strip()
        self.app_secret = str(vals.get("FEISHU_APP_SECRET") or "").strip()
        self.redirect_uri = redirect_uri or vals.get("FEISHU_OAUTH_REDIRECT_URI") or DEFAULT_REDIRECT
        self.scope = scope or vals.get("FEISHU_OAUTH_SCOPE") or DEFAULT_SCOPE
        self.auth_url = auth_url or vals.get("FEISHU_OAUTH_AUTHORIZE_URL") or DEFAULT_AUTH_URL
        self.token_url = token_url or vals.get("FEISHU_OAUTH_TOKEN_URL") or DEFAULT_TOKEN_URL
        self.userinfo_url = userinfo_url or vals.get("FEISHU_OAUTH_USERINFO_URL") or DEFAULT_USERINFO_URL
        state = (store_path or vals.get("FLOW_EXPERT_OAUTH_STORE")
                 or vals.get("FLOW_EXPERT_FEISHU_OAUTH_STORE"))
        if not state:
            state = str(Path.home() / ".flow-expert" / "oauth" / "feishu_user_session.json")
        self.store_path = Path(state).expanduser()
        self._transport = transport or self._http_json
        self._open_browser = open_browser or webbrowser.open

    @staticmethod
    def _http_json(method: str, url: str, *, body: Mapping[str, Any] | None = None,
                   headers: Mapping[str, str] | None = None, timeout: float = 30) -> Mapping[str, Any]:
        data = json.dumps(dict(body), ensure_ascii=False).encode("utf-8") if body is not None else None
        hdr = {"Content-Type": "application/json; charset=utf-8", **(dict(headers or {}))}
        req = urllib.request.Request(url, data=data, headers=hdr, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise FeishuOnlineError(f"OAuth endpoint HTTP {exc.code}", stage="document_authorization",
                                    reason="OAUTH_HTTP_ERROR", hint="检查应用重定向URI、开放平台权限与授权配置") from None
        except Exception as exc:
            raise FeishuOnlineError(f"OAuth endpoint error: {type(exc).__name__}", stage="document_authorization",
                                    reason="OAUTH_NETWORK_ERROR", hint="检查网络与开放平台端点") from None

    def _session(self) -> dict[str, Any] | None:
        try:
            if not self.store_path.is_file():
                return None
            d = json.loads(self.store_path.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or not d.get("open_id"):
                return None
            return d
        except Exception:
            return None

    def authorization_status(self) -> dict[str, Any]:
        d = self._session()
        if not d:
            return {"provider": "feishu", "authorized": False, "reason": "USER_AUTHORIZATION_REQUIRED",
                    "hint": "初始化时需用户通过飞书官方OAuth一键登录并授权文档管理；不得用应用自身open_id当用户"}
        exp = float(d.get("expires_at") or 0)
        return {"provider": "feishu", "authorized": bool(exp > time.time()),
                "expired": bool(exp <= time.time()), "open_id_sha256": _digest(str(d.get("open_id") or "")),
                "user_name": d.get("name") or "", "scopes": d.get("scope") or "",
                "has_refresh_token": bool(d.get("refresh_token"))}

    def build_authorize_url(self, state: str) -> str:
        if not self.app_id or not self.app_secret:
            raise FeishuOnlineError("missing FEISHU_APP_ID/FEISHU_APP_SECRET", stage="document_authorization",
                                    reason="MISSING_CREDENTIALS", hint="配置飞书应用凭据后再授权")
        q = urllib.parse.urlencode({"client_id": self.app_id, "response_type": "code",
                                    "redirect_uri": self.redirect_uri, "scope": self.scope, "state": state})
        return self.auth_url + ("&" if "?" in self.auth_url else "?") + q

    def _exchange(self, code: str) -> dict[str, Any]:
        raw = dict(self._transport("POST", self.token_url, body={
            "grant_type": "authorization_code", "client_id": self.app_id,
            "client_secret": self.app_secret, "code": code, "redirect_uri": self.redirect_uri,
        }))
        d = raw.get("data") if isinstance(raw.get("data"), Mapping) else raw
        tok = str(d.get("access_token") or "")
        if not tok:
            raise FeishuOnlineError("OAuth token exchange returned no access token", stage="document_authorization",
                                    reason="OAUTH_TOKEN_EXCHANGE_FAILED", hint="核对重定向URI、code有效期与应用授权")
        info = dict(self._transport("GET", self.userinfo_url, headers={"Authorization": f"Bearer {tok}"}))
        user = info.get("data") if isinstance(info.get("data"), Mapping) else info
        open_id = str(user.get("open_id") or "")
        if not open_id:
            raise FeishuOnlineError("OAuth userinfo returned no open_id", stage="document_authorization",
                                    reason="OAUTH_USERINFO_FAILED", hint="核对user_info权限与user_access_token")
        now = time.time()
        data = {"provider": "feishu", "app_id": self.app_id, "open_id": open_id,
                "name": str(user.get("name") or user.get("en_name") or ""),
                "access_token": tok, "refresh_token": str(d.get("refresh_token") or ""),
                "scope": str(d.get("scope") or self.scope),
                "expires_at": now + float(d.get("expires_in") or d.get("expire") or 7200),
                "authorized_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}
        _atomic_private(self.store_path, data)
        return self.authorization_status()

    def authorize_interactive(self, *, timeout: int = 180) -> dict[str, Any]:
        state = secrets.token_urlsafe(24)
        parsed = urllib.parse.urlparse(self.redirect_uri)
        if parsed.hostname not in ("127.0.0.1", "localhost") or not parsed.port:
            raise FeishuOnlineError("OAuth redirect must be local loopback with explicit port", stage="document_authorization",
                                    reason="OAUTH_REDIRECT_NOT_LOOPBACK", hint="将FEISHU_OAUTH_REDIRECT_URI设为飞书开放平台登记的本机回调地址")
        result: dict[str, Any] = {}
        done = threading.Event()
        expected_path = parsed.path or "/"
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass
            def do_GET(self) -> None:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if urllib.parse.urlparse(self.path).path != expected_path:
                    self.send_error(404); return
                if q.get("state", [""])[0] != state:
                    result.update(error="state_mismatch")
                elif q.get("error"):
                    result.update(error=q["error"][0])
                elif q.get("code"):
                    result.update(code=q["code"][0])
                else:
                    result.update(error="code_missing")
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.end_headers()
                self.wfile.write(("<!doctype html><meta charset=utf-8><h2>流程专家飞书授权" +
                                  ("完成，可关闭本页" if result.get("code") else "未完成，请回到终端查看") +
                                  "</h2>").encode("utf-8"))
                done.set()
        srv = http.server.HTTPServer((parsed.hostname, parsed.port), Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        try:
            self._open_browser(self.build_authorize_url(state))
            if not done.wait(timeout):
                return {"provider": "feishu", "authorized": False, "reason": "USER_AUTHORIZATION_TIMEOUT",
                        "hint": f"请在浏览器打开授权地址并在{timeout}秒内同意飞书文档权限"}
            if result.get("error") or not result.get("code"):
                return {"provider": "feishu", "authorized": False, "reason": "USER_AUTHORIZATION_FAILED",
                        "error": str(result.get("error") or "unknown")[:100]}
            return self._exchange(str(result["code"]))
        finally:
            srv.shutdown(); srv.server_close()

    def current_user_open_id(self) -> str:
        d = self._session()
        if not d or float(d.get("expires_at") or 0) <= time.time():
            return ""
        return str(d.get("open_id") or "")

    def verified_human_open_ids(self, adapter: Any) -> set[str]:
        """Humans proven by real user messages received by the installed bot.

        Bots/apps are never candidates: only sender_type == "user" counts.
        Uses the already-granted tenant IM read scope; no OAuth redirect and no
        manual open_id entry are required.
        """
        client = getattr(adapter, "client", adapter)
        humans: set[str] = set()
        chats = client.api_data("GET", "/im/v1/chats", params={"page_size": 50}, what="list bot chats")
        for chat in chats.get("items") or []:
            cid = chat.get("chat_id")
            if not cid:
                continue
            msgs = client.api_data("GET", "/im/v1/messages", params={
                "container_id_type": "chat", "container_id": cid,
                "page_size": 50, "sort_type": "ByCreateTimeDesc",
            }, what="verify human message identity")
            for item in msgs.get("items") or []:
                s = item.get("sender") or {}
                if str(s.get("sender_type") or "") == "user" and str(s.get("id_type") or "open_id") == "open_id" and s.get("id"):
                    humans.add(str(s["id"]))
        return humans

    def resolve_current_user(self, adapter: Any, candidate: str = "") -> tuple[str, str]:
        """Resolve the real human: OAuth first, else verified configured chat user."""
        oauth = self.current_user_open_id()
        if oauth:
            return oauth, "feishu_oauth_user_session"
        pref = str(candidate or self.configured_user_open_id or "").strip()
        humans = self.verified_human_open_ids(adapter)
        if pref and pref in humans:
            return pref, "configured_user_verified_as_human_in_bot_chat"
        if not pref and len(humans) == 1:
            return next(iter(humans)), "sole_human_verified_in_bot_chat"
        return "", "human_identity_unresolved"

    def ensure_document_edit_access(self, adapter: Any, resource_type: str, token: str,
                                    user_open_id: str) -> dict[str, Any]:
        """Give the verified human read-write access and verify it by readback.

        This is deliberately separate from ownership transfer: a generated
        document must be editable from its first write, long before finalize.
        An existing viewer is upgraded; a missing collaborator is added.
        """
        open_id = str(user_open_id or "").strip()
        if not open_id:
            return {"ok": False, "reason": "USER_AUTHORIZATION_REQUIRED",
                    "readback_verified": False, "write_calls": 0}
        # The delivery contract is full_access: edit alone is insufficient and
        # is upgraded just like view. Owner itself already has full control.
        editable = {"full_access"}
        owner = adapter.doc_owner_status(token, open_id, resource_type=resource_type)
        if owner.get("verified") and owner.get("owner_matches"):
            return {"ok": True, "already_user_owned": True, "already_editable": True,
                    "member_added": False, "member_updated": False, "write_calls": 0,
                    "readback_verified": True, "effective_perm": "owner",
                    "target_sha256": _digest(open_id)}

        def _member() -> tuple[bool, str, str]:
            members = adapter.doc_permission_members(token, resource_type=resource_type)
            for m in members:
                if str(m.get("member_type") or "openid") == "openid" and str(m.get("member_id") or "") == open_id:
                    return True, str(m.get("perm") or ""), str(m.get("perm_type") or "")
            return False, "", ""

        present, perm_before, perm_type = _member()
        added = updated = False
        if present and perm_before in editable:
            return {"ok": True, "already_user_owned": False, "already_editable": True,
                    "member_added": False, "member_updated": False, "write_calls": 0,
                    "readback_verified": True, "effective_perm": perm_before,
                    "perm_type": perm_type, "target_sha256": _digest(open_id)}
        if present:
            updater = getattr(adapter, "update_doc_permission_member", None)
            if not callable(updater):
                return {"ok": False, "reason": "EDIT_PERMISSION_UPGRADE_UNSUPPORTED",
                        "member_present": True, "previous_perm": perm_before,
                        "readback_verified": False, "write_calls": 0,
                        "target_sha256": _digest(open_id)}
            update_kwargs: dict[str, Any] = {"resource_type": resource_type, "perm": "full_access"}
            if perm_type in ("container", "single_page"):
                update_kwargs["perm_type"] = perm_type
            updater(token, open_id, **update_kwargs)
            updated = True
        else:
            adapter.add_doc_permission_member(token, open_id, resource_type=resource_type, perm="full_access")
            added = True
        present_after, perm_after, perm_type_after = _member()
        ok = bool(present_after and perm_after in editable)
        return {"ok": ok, "already_user_owned": False, "already_editable": False,
                "member_added": added, "member_updated": updated,
                "write_calls": int(added or updated), "readback_verified": present_after,
                "effective_perm": perm_after or None, "perm_type": perm_type_after or None,
                "reason": None if ok else "EDIT_ACCESS_READBACK_FAILED",
                "target_sha256": _digest(open_id)}

    def ensure_document_owner(self, adapter: Any, resource_type: str, token: str,
                              user_open_id: str) -> dict[str, Any]:
        """Ensure the OAuth-authenticated human owns this resource and read back."""
        open_id = str(user_open_id or "").strip()
        if not open_id:
            return {"ok": False, "reason": "USER_AUTHORIZATION_REQUIRED", "readback_verified": False}
        status = adapter.doc_owner_status(token, open_id, resource_type=resource_type)
        already = bool(status.get("owner_matches"))
        added = transferred = False
        if not already:
            members = adapter.doc_permission_members(token, resource_type=resource_type)
            is_member = any(m.get("member_type") == "openid" and m.get("member_id") == open_id for m in members)
            if not is_member:
                adapter.add_doc_permission_member(token, open_id, resource_type=resource_type, perm="full_access")
                added = True
            adapter.transfer_doc_owner(token, open_id, resource_type=resource_type)
            transferred = True
            status = adapter.doc_owner_status(token, open_id, resource_type=resource_type)
        ok = bool(status.get("verified") and status.get("owner_matches"))
        return {"ok": ok, "already_user_owned": already, "member_added": added,
                "transferred": transferred, "owner_matches_user": bool(status.get("owner_matches")),
                "readback_verified": bool(status.get("verified")),
                "owner_sha256": status.get("owner_sha256"), "target_sha256": _digest(open_id)}


# ---------------------------------------------------------------------------
# Provider factory helpers used by the generic document_platforms registry.
# Keeping Feishu-specific class names/env keys in this adapter boundary lets
# orchestration code depend only on the neutral registry API above.
# ---------------------------------------------------------------------------

def credentials_present(*, env: Any = None, env_file: Any = None) -> bool:
    from ..feishu_online import config_from_env
    try:
        cfg = config_from_env(env=env, env_file=env_file)
        return bool(cfg.app_id and cfg.app_secret)
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# Read-only current-user display name lookup (contact/v3/users/{open_id})
# ---------------------------------------------------------------------------

_USER_NAME_CACHE: dict[tuple[str, str, str], tuple[float, str | None]] = {}
_USER_NAME_CACHE_LOCK = threading.Lock()
_USER_NAME_SUCCESS_TTL = 3600.0
_USER_NAME_FAILURE_TTL = 60.0


def lookup_feishu_user_name(open_id: str, *, env: Mapping[str, str] | None = None,
                            env_file: str | Path | None = None,
                            timeout: float = 4.0) -> str | None:
    """Resolve a Feishu user's account display name (read-only, best-effort).

    Uses tenant_access_token + ``GET /contact/v3/users/{open_id}?user_id_type=open_id``.
    Only the account display ``name`` is returned. Any missing credentials,
    missing permission, timeout or transport error returns ``None`` quickly; no
    secret is logged and no message is sent. Successes (and short-lived
    failures) are cached per process keyed without the app secret.
    """
    oid = str(open_id or "").strip()
    if not oid:
        return None
    file_path: Path | None = None
    if env_file is not None:
        try:
            p = Path(str(env_file)).expanduser()
            if p.is_file():
                file_path = p
        except Exception:  # noqa: BLE001
            file_path = None
    try:
        from ..feishu_online import FeishuClient, config_from_env
        cfg = config_from_env(env=env, env_file=file_path)
    except Exception:  # noqa: BLE001 - missing credentials/config -> no resolution, never block
        return None
    key = (str(cfg.base_url or ""), str(cfg.app_id or ""), oid)
    now = time.monotonic()
    with _USER_NAME_CACHE_LOCK:
        hit = _USER_NAME_CACHE.get(key)
        if hit is not None:
            ttl = _USER_NAME_SUCCESS_TTL if hit[1] else _USER_NAME_FAILURE_TTL
            if now - hit[0] < ttl:
                return hit[1]
    name: str | None = None
    try:
        fast = dataclasses.replace(
            cfg, timeout=min(float(cfg.timeout or timeout), float(timeout)),
            max_retries=0, backoff_base=0.0, jitter_ratio=0.0,
        )
        client = FeishuClient(fast)
        data = client.api_data(
            "GET", "/contact/v3/users/" + urllib.parse.quote(oid, safe=""),
            params={"user_id_type": "open_id"}, what="resolve current user display name",
        )
        user = data.get("user") if isinstance(data, Mapping) else None
        if isinstance(user, Mapping):
            raw_name = user.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                name = raw_name.strip()
    except Exception:  # noqa: BLE001 - network/permission failure returns None quickly
        name = None
    with _USER_NAME_CACHE_LOCK:
        _USER_NAME_CACHE[key] = (now, name)
    return name


def create_adapter(*, env: Any = None, env_file: Any = None) -> tuple[Any, Any]:
    from ..feishu_online import FeishuOnlineAdapter, config_from_env
    cfg = config_from_env(env=env, env_file=env_file)
    return FeishuOnlineAdapter(cfg), cfg


def create_comment_gateway(adapter: Any) -> Any:
    from ..online_review import FeishuCommentGateway
    return FeishuCommentGateway(getattr(adapter, "client", adapter))


def is_formal_writable_adapter(adapter: Any) -> bool:
    from ..feishu_online import FeishuOnlineAdapter, ReadOnlyAdapter
    return isinstance(adapter, FeishuOnlineAdapter) and not isinstance(adapter, ReadOnlyAdapter)
