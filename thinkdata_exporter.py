from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Optional, Tuple, Union

import requests
import websocket
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding

from protocol import ProtocolError, decode_frame, nested_get


LOG = logging.getLogger("thinkdata-exporter")


class ExportError(RuntimeError):
    pass


def rsa_encrypt_password(password: str, public_key_pem: str) -> str:
    if not password:
        raise ExportError("密码不能为空")
    if not public_key_pem.strip():
        raise ExportError("RSA 公钥不能为空")
    public_key = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
    encrypted = public_key.encrypt(
        password.encode("utf-8"),
        padding.PKCS1v15(),
    )
    return base64.b64encode(encrypted).decode("ascii")


def load_public_key(login_cfg: dict[str, Any]) -> str:
    if login_cfg.get("public_key_env"):
        value = os.environ.get(str(login_cfg["public_key_env"]))
        if value:
            return normalize_public_key(value)
    if login_cfg.get("public_key_file"):
        return Path(login_cfg["public_key_file"]).read_text(encoding="utf-8")
    if login_cfg.get("public_key"):
        return normalize_public_key(str(login_cfg["public_key"]))
    raise ExportError(
        "缺少登录 RSA 公钥；请配置 login.public_key_env、"
        "login.public_key_file 或 login.public_key"
    )


def normalize_public_key(value: str) -> str:
    value = value.strip()
    if "BEGIN PUBLIC KEY" in value:
        return value.replace("\\n", "\n")
    lines = [value[index : index + 64] for index in range(0, len(value), 64)]
    body = "\n".join(lines)
    return f"-----BEGIN PUBLIC KEY-----\n{body}\n-----END PUBLIC KEY-----\n"


@dataclass
class Timeouts:
    login: int = 30
    query: int = 300
    export: int = 900
    download: int = 300


class ThinkDataExporter:
    def __init__(self, config: dict[str, Any], username: str, password: str):
        self.config = config
        self.username = username
        self.password = password
        self.base_url = config["base_url"].rstrip("/")
        self.project_id = int(config["project_id"])
        raw_timeouts = config.get("timeouts", {})
        self.timeouts = Timeouts(
            login=int(raw_timeouts.get("login_seconds", 30)),
            query=int(raw_timeouts.get("query_seconds", 300)),
            export=int(raw_timeouts.get("export_seconds", 900)),
            download=int(raw_timeouts.get("download_seconds", 300)),
        )
        self.http = requests.Session()
        self.http.headers.update(
            {
                "Accept": "application/json",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/149.0.0.0 Safari/537.36"
                ),
            }
        )
        self.access_token: Optional[str] = None
        self.ws: Optional[websocket.WebSocket] = None

    def login(self) -> None:
        login_cfg = self.config.get("login", {})
        payload = dict(login_cfg.get("extra_fields", {}))
        payload[login_cfg.get("username_field", "username")] = self.username
        public_key = load_public_key(login_cfg)
        payload[login_cfg.get("password_field", "password")] = rsa_encrypt_password(
            self.password,
            public_key,
        )
        url = self.base_url + login_cfg.get("path", "/v1/oauth/loginForToken")

        LOG.info("登录并获取短期访问令牌")
        # 网页登录前通常会先访问首页以取得会话 Cookie。部分私有化部署
        # 会在缺少这一步或缺少同源请求头时返回 HTTP 200 + “非法操作”。
        if login_cfg.get("warmup", True):
            warmup_path = login_cfg.get("warmup_path", "/")
            warmup = self.http.get(
                self.base_url + warmup_path,
                timeout=self.timeouts.login,
            )
            self._raise_http(warmup, "初始化登录会话失败")
        login_headers = {
            "Origin": self.config.get("origin", self.base_url),
            "Referer": self.base_url + "/",
            "X-Requested-With": "XMLHttpRequest",
        }
        login_headers.update(login_cfg.get("headers", {}))
        response = self.http.post(
            url,
            data=payload,
            headers=login_headers,
            timeout=self.timeouts.login,
        )
        self._raise_http(response, "登录失败")
        body = response.json()
        return_code = body.get("return_code", body.get("code"))
        return_message = body.get(
            "return_message",
            body.get("message", body.get("msg", "")),
        )
        if return_code not in (None, 0, "0", 200, "200"):
            raise ExportError(
                f"登录业务校验失败：code={return_code}，message={return_message}"
            )
        token_path = login_cfg.get(
            "access_token_path", "data.oAuthLoginInfo.accessToken"
        )
        try:
            token = nested_get(body, token_path)
        except ProtocolError as exc:
            top_keys = sorted(str(key) for key in body.keys())
            data = body.get("data")
            data_keys = (
                sorted(str(key) for key in data.keys())
                if isinstance(data, dict)
                else []
            )
            raise ExportError(
                f"{exc}；业务消息={return_message!r}；"
                f"响应顶层字段={top_keys}；data字段={data_keys}"
            ) from exc
        if not isinstance(token, str) or not token.strip():
            raise ExportError("登录成功，但 accessToken 为空")
        self.access_token = token.strip()
        self.http.headers.update(
            {
                "Authorization": f"Bearer {self.access_token}",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        expires_path = login_cfg.get("expires_path", "data.oAuthLoginInfo.expires")
        try:
            LOG.info("令牌有效期字段：%s 秒", nested_get(body, expires_path))
        except ProtocolError:
            LOG.info("令牌获取成功")

    def connect_ws(self) -> None:
        if not self.access_token:
            raise ExportError("必须先登录")
        template = self.config.get("ws_url") or self._default_ws_url()
        ws_url = template.format(
            access_token=self.access_token,
            connection_id=str(uuid.uuid4()),
        )
        origin = self.config.get("origin", self.base_url)
        headers: list[str] = []
        if self.config.get("ws_send_authorization", False):
            headers.append(f"Authorization: Bearer {self.access_token}")
        for key, value in self.config.get("ws_headers", {}).items():
            headers.append(f"{key}: {str(value).format(access_token=self.access_token)}")
        cookie = "; ".join(f"{item.name}={item.value}" for item in self.http.cookies)
        safe_ws_url = ws_url.replace(self.access_token, "<access_token>")
        LOG.info("连接 WebSocket：%s", safe_ws_url.split("?", 1)[0])
        self.ws = websocket.create_connection(
            ws_url,
            header=headers,
            origin=origin,
            cookie=cookie or None,
            timeout=10,
        )

    def _default_ws_url(self) -> str:
        parsed = urlparse(self.base_url)
        if not parsed.scheme or not parsed.netloc:
            raise ExportError("base_url 格式不正确，无法自动生成 WebSocket 地址")
        scheme = "wss" if parsed.scheme == "https" else "ws"
        path = self.config.get(
            "ws_path",
            "/v1/ta-websocket/query/{access_token}",
        )
        if not path.startswith("/"):
            path = "/" + path
        return f"{scheme}://{parsed.netloc}{path}"

    def execute_sql(self, sql: str) -> Tuple[Union[int, str], str]:
        if not self.ws:
            raise ExportError("WebSocket 尚未连接")
        query_cfg = self.config.get("query", {})
        request_id = f"WS_SQLIDE@@{uuid.uuid4().hex[:8]}"
        qp_object = {
            "events": {"sql": sql, "sqlVoParams": []},
            "eventView": {"sqlViewParams": []},
            "visualView": {"orderBys": []},
        }
        qp_json = json.dumps(qp_object, ensure_ascii=False, separators=(",", ":"))
        message = [
            "data",
            {
                "requestId": request_id,
                "projectId": self.project_id,
                "qp": qp_json,
                "eventModel": int(query_cfg.get("event_model", 10)),
                "querySource": query_cfg.get("query_source", "sqlIde"),
                "searchSource": query_cfg.get("search_source", "model_search"),
                "isVisualInitialQuery": False,
                "useCache": False,
            },
            {"channel": query_cfg.get("channel", "ta")},
        ]
        LOG.info("提交 SQL 查询，requestId=%s", request_id)
        self.ws.send(json.dumps(message, ensure_ascii=False))
        deadline = time.monotonic() + self.timeouts.query

        while time.monotonic() < deadline:
            frame = self._receive_frame()
            if frame[0] == "heartbeat":
                self._send_heartbeat()
                continue
            if frame[0] != "data" or len(frame) < 2 or not isinstance(frame[1], dict):
                continue
            body = frame[1]
            if body.get("requestId") != request_id:
                continue
            progress = body.get("progress")
            if progress is not None:
                LOG.info("SQL 查询进度：%s%%", progress)
            if progress != 100:
                continue
            data = body.get("result", {}).get("data", {})
            if not data.get("isSuccess", False):
                raise ExportError(
                    "SQL 查询失败：" + json.dumps(body, ensure_ascii=False)[:2000]
                )
            query_id = data.get("queryId")
            if query_id is None:
                raise ExportError("SQL 查询成功，但响应中没有 result.data.queryId")
            LOG.info(
                "SQL 查询完成：queryId=%s，总行数字段=%s，页面预览行数=%s",
                query_id,
                data.get("lineNumber"),
                len(data.get("rows", [])),
            )
            return query_id, qp_json
        raise ExportError("等待 SQL 查询结果超时")

    def create_export_task(self, query_id: Union[int, str], qp_json: str) -> int:
        export_cfg = self.config.get("export", {})
        url = self.base_url + export_cfg.get(
            "create_path", "/v1/ta/taIde/sqlSearchDownloadAsync"
        )
        report_id = export_cfg.get("report_id")
        if report_id is None:
            # 兼容少数返回数字 queryId 的版本；当前集群的 Trino queryId
            # 是带下划线的字符串，不能用作后端要求的 Long reportId。
            if isinstance(query_id, int) or str(query_id).isdigit():
                report_id = query_id
            else:
                raise ExportError(
                    "缺少数字型 export.report_id；请从网页导出请求的 Payload 中获取"
                )
        if not str(report_id).isdigit():
            raise ExportError("export.report_id 必须是数字")

        # files=(None, value) 让 requests 生成与网页一致的 multipart/form-data。
        form = {
            "projectId": (None, str(self.project_id)),
            "qp": (None, qp_json),
            "reportId": (None, str(report_id)),
        }
        LOG.info("创建全量 CSV 导出任务，reportId=%s", report_id)
        response = self.http.post(url, files=form, timeout=self.timeouts.login)
        self._raise_http(response, "创建导出任务失败")
        body = response.json()
        if body.get("return_code") not in (None, 0):
            raise ExportError("创建导出任务失败：" + json.dumps(body, ensure_ascii=False))
        task_id = nested_get(body, "data.taskId")
        LOG.info("导出任务已创建：taskId=%s", task_id)
        return int(task_id)

    def wait_export(self, task_id: int) -> None:
        if not self.ws:
            raise ExportError("WebSocket 尚未连接")
        deadline = time.monotonic() + self.timeouts.export
        last_progress: Any = None
        LOG.info("等待服务器生成 CSV")
        while time.monotonic() < deadline:
            frame = self._receive_frame()
            if frame[0] == "heartbeat":
                self._send_heartbeat()
                continue
            if frame[0] != "task_info" or len(frame) < 2 or not isinstance(frame[1], dict):
                continue
            info = frame[1]
            if int(info.get("taskId", -1)) != task_id:
                continue
            progress = info.get("progress")
            status = str(info.get("status", ""))
            if progress != last_progress:
                LOG.info("导出进度：%s%%，状态=%s", progress, status)
                last_progress = progress
            if status == "async_ok":
                return
            if status in {"async_fail", "async_error", "failed", "error"}:
                raise ExportError(f"导出任务失败：{info}")
        raise ExportError("等待导出任务完成超时")

    def download(self, task_id: int, output_dir: Path) -> Path:
        if not self.access_token:
            raise ExportError("必须先登录")
        export_cfg = self.config.get("export", {})
        url = self.base_url + export_cfg.get(
            "download_path", "/v1/ta/auth/manage/task/taskFileDownload"
        )
        params = {
            "access_token": self.access_token,
            "projectId": self.project_id,
            "taskId": task_id,
        }
        deadline = time.monotonic() + self.timeouts.download
        response: Optional[requests.Response] = None
        while time.monotonic() < deadline:
            response = self.http.get(url, params=params, stream=True, timeout=60)
            if response.status_code == 200:
                break
            if response.status_code not in {404, 409, 425, 429, 503}:
                self._raise_http(response, "下载 CSV 失败")
            response.close()
            time.sleep(2)
        else:
            raise ExportError("等待 CSV 文件可下载超时")

        assert response is not None
        output_dir.mkdir(parents=True, exist_ok=True)
        target = self._timestamped_csv_path(output_dir)
        temporary = target.with_suffix(target.suffix + ".part")
        with temporary.open("wb") as handle:
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    handle.write(chunk)
        response.close()
        temporary.replace(target)
        LOG.info("CSV 下载完成：%s", target.resolve())
        return target

    @staticmethod
    def _timestamped_csv_path(output_dir: Path) -> Path:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        target = output_dir / f"{timestamp}.csv"
        if not target.exists():
            return target
        index = 1
        while True:
            candidate = output_dir / f"{timestamp}_{index}.csv"
            if not candidate.exists():
                return candidate
            index += 1

    def close(self) -> None:
        if self.ws:
            self.ws.close()
            self.ws = None
        self.http.close()

    def _receive_frame(self) -> list[Any]:
        assert self.ws is not None
        try:
            return decode_frame(self.ws.recv())
        except websocket.WebSocketTimeoutException:
            self._send_heartbeat()
            return ["timeout"]

    def _send_heartbeat(self) -> None:
        if self.ws:
            self.ws.send(json.dumps(["heartbeat", ""]))

    @staticmethod
    def _raise_http(response: requests.Response, prefix: str) -> None:
        if response.ok:
            return
        # 不输出请求头或 URL 查询参数，避免 Token 进入日志。
        text = response.text[:1000]
        raise ExportError(f"{prefix}：HTTP {response.status_code}，响应={text}")


def read_sql(args: argparse.Namespace) -> str:
    if args.sql is not None:
        sql = args.sql
    elif args.sql_file == "-":
        sql = sys.stdin.read()
    else:
        sql = Path(args.sql_file).read_text(encoding="utf-8")
    if not sql.strip():
        raise ExportError("SQL 不能为空")
    return sql.strip()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="执行 ThinkingData SQL 并下载全量 CSV")
    parser.add_argument("--config", default="config.json", help="配置文件路径")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--sql", help="直接传入 SQL")
    source.add_argument("--sql-file", help="SQL 文件路径；- 表示从标准输入读取")
    parser.add_argument("--output-dir", default="downloads", help="CSV 输出目录")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    try:
        config = json.loads(Path(args.config).read_text(encoding="utf-8"))
        login_cfg = config.get("login", {})
        username = os.environ[login_cfg.get("username_env", "TA_USERNAME")]
        password = os.environ[login_cfg.get("password_env", "TA_PASSWORD")]
        sql = read_sql(args)
        exporter = ThinkDataExporter(config, username, password)
        try:
            exporter.login()
            exporter.connect_ws()
            query_id, qp_json = exporter.execute_sql(sql)
            task_id = exporter.create_export_task(query_id, qp_json)
            exporter.wait_export(task_id)
            target = exporter.download(task_id, Path(args.output_dir))
            print(target.resolve())
        finally:
            exporter.close()
        return 0
    except KeyError as exc:
        LOG.error("缺少环境变量或配置字段：%s", exc)
    except (
        OSError,
        ValueError,
        requests.RequestException,
        websocket.WebSocketException,
        ExportError,
        ProtocolError,
    ) as exc:
        LOG.error("%s", exc)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
