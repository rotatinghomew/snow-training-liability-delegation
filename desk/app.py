"""本地业务受理端：承约、保险答复、场馆接纳与后续复核入口。

在只读合作方资料（transcript）之上叠加本地来件流水（journal），
按角色（俱乐部 / 保险方 / 场馆）提供不同视图。所有本地写入都先经
:mod:`desk.engine` 核验，不能核验通过的请求以 409 退回并附缺项。
"""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from transcript import load
from desk import engine


ROLE_SOURCES = {
    "club": {"club", "teams"},
    "cover": {"cover"},
    "operators": {"operators"},
}


class Desk:
    """持有基础来件与本地流水，线程安全地派生业务视图。"""

    def __init__(self, records, journal_path=None):
        self._base = list(records)
        self._journal_path = Path(journal_path) if journal_path else None
        self._local = []
        self._lock = threading.Lock()
        self._counter = 0
        if self._journal_path and self._journal_path.exists():
            with self._journal_path.open(encoding="utf-8") as stream:
                self._local = [json.loads(line) for line in stream if line.strip()]
            self._counter = len(self._local)

    # -- 流水 ---------------------------------------------------------------
    def records(self):
        with self._lock:
            return list(self._base) + list(self._local)

    def view(self, as_of=None):
        return engine.derive(self.records(), as_of=as_of)

    def append(self, source, kind, payload, relates_to=None, observed=None):
        with self._lock:
            self._counter += 1
            record_id = f"local-{kind}-{self._counter:04d}"
            if observed is None:
                observed = max(
                    (row["observed"] for row in self._base + self._local),
                    default=0) + 1
            row = {
                "observed": observed,
                "source": source,
                "kind": kind,
                "record_id": record_id,
                "relates_to": list(relates_to or []),
                "payload": payload,
            }
            self._local.append(row)
            if self._journal_path:
                with self._journal_path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")
            return row

    # -- 视图过滤 -----------------------------------------------------------
    def role_view(self, role, as_of=None):
        full = self.view(as_of)
        visible_sources = ROLE_SOURCES[role]
        visible = [
            row for row in self.records()
            if (as_of is None or row["observed"] <= as_of)
            and row["source"] in visible_sources
        ]
        return full, visible

    # -- 业务动作 -----------------------------------------------------------
    def _find_group(self, records, group_id):
        return next((row for row in records
                     if row["kind"] == "group" and row["record_id"] == group_id),
                    None)

    def submit_commitment(self, body):
        """承约入口：俱乐部具名代表提交签认，先核验授权边界与缺项。"""
        required = ["group", "person", "responsible_org", "headcount"]
        missing = [key for key in required if key not in body]
        if missing:
            return 400, {"message": f"缺少字段：{', '.join(missing)}"}
        records = self.records()
        index = engine.by_id(records)
        group_row = self._find_group(records, body["group"])
        if group_row is None:
            return 404, {"message": f"未登记小队 {body['group']}"}
        authority_views = engine._effective_authorities(records)
        for row in records:
            if row["kind"] != "authority":
                continue
            person_ref = next((ref for ref in row["relates_to"]
                               if index.get(ref, {}).get("kind") == "person"), None)
            if person_ref:
                authority_views[row["record_id"]]["_direct_person"] = \
                    index[person_ref]["payload"]["person"]
        moment = body.get("observed")
        if moment is None:
            moment = max((row["observed"] for row in records), default=0) + 1
        auth = engine.evaluate_authority(
            records, authority_views, body["responsible_org"], body["person"],
            moment, group_row["payload"]["area"], body["headcount"])
        if not auth["ok"]:
            return 409, {"message": "签认未通过授权核验", "evaluation": auth}
        cover = engine.evaluate_cover(
            records, index, group_row,
            headcount_override=body["headcount"])
        if not cover["ok"]:
            return 409, {"message": "签认缺少适用承保", "evaluation": cover}
        relates = [body["group"], auth["authority"]] + cover["policy_choices"]
        row = self.append("club", "commitment", {
            "person": body["person"],
            "responsible_org": body["responsible_org"],
            "headcount": body["headcount"],
            "version": body.get("version", 1),
        }, relates_to=relates, observed=body.get("observed"))
        return 201, {"record": row, "authority": auth, "cover": cover}

    def submit_cover_reply(self, body):
        """保险答复入口：保单 / 批单 / 撤保。"""
        kind = body.get("kind", "policy")
        if kind not in ("policy", "withdraw"):
            return 400, {"message": "kind 仅支持 policy / withdraw"}
        payload = dict(body.get("payload", {}))
        relates_to = body.get("relates_to", [])
        if kind == "policy":
            for key in ("policy", "allowed_groups", "shared_headcount",
                        "from", "until", "coverage"):
                if key not in payload:
                    return 400, {"message": f"保单缺少字段：{key}"}
        else:
            for key in ("at", "groups", "areas"):
                if key not in payload:
                    return 400, {"message": f"撤保缺少字段：{key}"}
            known = {row["record_id"] for row in self.records()}
            unknown = [ref for ref in relates_to if ref not in known]
            if unknown:
                return 404, {"message": f"关联来件不存在：{unknown}"}
        row = self.append("cover", kind, payload,
                          relates_to=relates_to, observed=body.get("observed"))
        return 201, {"record": row}

    def admit(self, body):
        """场馆接纳入口：入口核验代表、交接内容与适用承保凭证后确认。"""
        if "group" not in body or "facility_ref" not in body:
            return 400, {"message": "缺少 group 或 facility_ref"}
        view = self.view()
        evaluation = next((item for item in view["groups"]
                           if item["group"] == body["group"]), None)
        if evaluation is None:
            return 404, {"message": f"未登记小队 {body['group']}"}
        if evaluation["gaps"]:
            return 409, {
                "message": "存在未补齐缺项，不能确认接纳",
                "group": body["group"], "gaps": evaluation["gaps"],
                "rebook": view["rebook"],
            }
        received_at = body.get("received_at")
        observed = body.get("observed")
        if received_at is None:
            received_at = observed or max(
                (row["observed"] for row in self.records()), default=0) + 1
        relates = []
        if evaluation["commitment"]:
            relates.append(evaluation["commitment"]["record_id"])
        if evaluation["cover"].get("policy_choices"):
            relates.append(evaluation["cover"]["policy_choices"][0])
        row = self.append("operators", "receipt", {
            "facility_ref": body["facility_ref"],
            "state": "accepted",
            "received_at": received_at,
            "groups": [body["group"]],
        }, relates_to=relates, observed=observed)
        refreshed = self.view()
        new_state = next(item for item in refreshed["groups"]
                         if item["group"] == body["group"])
        return 201, {"record": row, "group_state": new_state}

    def request_rebook(self, body):
        """改约入口：未接纳小队可改签，未受影响小队保持有效。"""
        for key in ("group", "area", "from", "until", "headcount"):
            if key not in body:
                return 400, {"message": f"缺少字段：{key}"}
        records = self.records()
        index = engine.by_id(records)
        group_row = self._find_group(records, body["group"])
        if group_row is None:
            return 404, {"message": f"未登记小队 {body['group']}"}
        view = engine.derive(records)
        evaluation = next(item for item in view["groups"]
                          if item["group"] == body["group"])
        if evaluation["receipt"] and evaluation["receipt"]["confirmed"] \
                and evaluation["bucket"] != "onsite":
            return 409, {"message": "已接纳仍有效的小队不办理改约，"
                                    "换人只能为尚未接纳的队伍或下一时段办理"}
        option = {"from": body["from"], "until": body["until"],
                  "area": body["area"]}
        authority_views = engine._effective_authorities(records)
        for row in records:
            if row["kind"] != "authority":
                continue
            person_ref = next((ref for ref in row["relates_to"]
                               if index.get(ref, {}).get("kind") == "person"), None)
            if person_ref:
                authority_views[row["record_id"]]["_direct_person"] = \
                    index[person_ref]["payload"]["person"]
        check = engine.evaluate_rebook_option(
            records, index, authority_views, group_row, option,
            body["headcount"])
        if check["gaps"]:
            return 409, {"message": "改约时段不可办", "evaluation": check}
        row = self.append("operators", "proposal", {
            "area": body["area"], "headcount": body["headcount"],
            "from": body["from"], "until": body["until"],
            "version": body.get("version", 2),
        }, relates_to=[body["group"]], observed=body.get("observed"))
        return 201, {"record": row, "evaluation": check}


def make_handler(desk):
    class DeskHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, body):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def read_body(self):
            length = int(self.headers.get("Content-Length", 0))
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except json.JSONDecodeError:
                return None

        def do_GET(self):
            request = urlsplit(self.path)
            query = parse_qs(request.query)
            try:
                as_of = int(query["as_of"][0]) if "as_of" in query else None
            except ValueError:
                self.reply(400, {"message": "as_of 应为整数"})
                return
            path = request.path
            if path == "/":
                self.reply(200, {"entries": [
                    "GET /review?as_of=",
                    "GET /portal/club?as_of=",
                    "GET /portal/cover?as_of=",
                    "GET /portal/operators?as_of=",
                    "POST /actions/commitment",
                    "POST /actions/cover-reply",
                    "POST /actions/admit",
                    "POST /actions/rebook",
                    "POST /observations",
                ]})
                return
            if path == "/review":
                self.reply(200, desk.view(as_of))
                return
            if path.startswith("/portal/"):
                role = path.split("/")[-1]
                if role not in ROLE_SOURCES:
                    self.reply(404, {"message": "未登记的角色入口"})
                    return
                full, visible = desk.role_view(role, as_of)
                self.reply(200, _role_payload(role, full, visible, as_of))
                return
            self.reply(404, {"message": "未找到业务入口"})

        def do_POST(self):
            body = self.read_body()
            if body is None:
                self.reply(400, {"message": "请求体应为 JSON"})
                return
            routes = {
                "/actions/commitment": desk.submit_commitment,
                "/actions/cover-reply": desk.submit_cover_reply,
                "/actions/admit": desk.admit,
                "/actions/rebook": desk.request_rebook,
                "/observations": lambda payload: (
                    201, {"record": desk.append(
                        payload["source"], payload["kind"], payload["payload"],
                        payload.get("relates_to", []),
                        payload.get("observed"))}),
            }
            action = routes.get(urlsplit(self.path).path)
            if action is None:
                self.reply(404, {"message": "未找到业务入口"})
                return
            try:
                status, payload = action(body)
            except KeyError as error:
                status, payload = 400, {"message": f"缺少字段：{error.args[0]}"}
            self.reply(status, payload)

    return DeskHandler


def _role_payload(role, full, visible, as_of):
    """按角色裁剪视图：各方只看自己承诺、承保或接纳的部分。"""
    if role == "club":
        orgs = sorted({
            row["payload"]["organisation"] for row in visible
            if row["kind"] == "authority"})
        teams = []
        for evaluation in full["groups"]:
            if evaluation["team"] not in orgs:
                continue
            teams.append({
                "group": evaluation["group"],
                "team": evaluation["team"],
                "window": evaluation["window"],
                "headcount": evaluation["headcount"],
                "commitment": evaluation["commitment"],
                "gaps": evaluation["gaps"],
                "bucket": evaluation["bucket"],
            })
        return {
            "role": "club", "as_of": full["as_of"],
            "organisations": orgs,
            "my_authorities": [a for a in full["authorities"]
                               if a["organisation"] in orgs],
            "my_groups": teams,
            "shared_confirmation": full["shared_confirmation"],
        }
    if role == "cover":
        my_policies = []
        for row in visible:
            if row["kind"] != "policy":
                continue
            cap = full["capacity"].get(row["record_id"])
            my_policies.append({
                "record_id": row["record_id"],
                "policy": row["payload"]["policy"],
                "window": [row["payload"]["from"], row["payload"]["until"]],
                "shared_headcount": row["payload"]["shared_headcount"],
                "coverage": row["payload"]["coverage"],
                "allowed_groups": row["payload"]["allowed_groups"],
                "withdrawn_at": cap["withdrawn_at"] if cap else None,
                "segments": cap["segments"] if cap else [],
                "over_cap_windows": cap["over_cap_windows"] if cap else [],
            })
        return {
            "role": "cover", "as_of": full["as_of"],
            "my_policies": my_policies,
            "withdrawals": full["withdrawals"],
        }
    # operators
    return {
        "role": "operators", "as_of": full["as_of"],
        "admissible": [
            {"group": item["group"], "team": item["team"],
             "area": item["area"], "headcount": item["headcount"],
             "window": item["window"], "capacity": item["capacity"]}
            for item in full["groups"]
            if item["admissible"] and item["bucket"] != "accepted"
        ],
        "buckets": full["buckets"],
        "onsite_matters": [
            {"group": item["group"], "team": item["team"],
             "reasons": item["onsite_reasons"], "gaps": item["gaps"],
             "receipt": item["receipt"]}
            for item in full["groups"] if item["bucket"] == "onsite"
        ],
        "capacity": full["capacity"],
        "rebook": full["rebook"],
        "shared_confirmation": full["shared_confirmation"],
        "receipts": full["receipts"],
    }


def serve(host, port, journal_path=None, root=None):
    _, records = load(root) if root else load()
    desk = Desk(records, journal_path)
    server = ThreadingHTTPServer((host, port), make_handler(desk))
    server.desk = desk
    return server


def main():
    parser = argparse.ArgumentParser(description="训练接纳本地业务受理端")
    parser.add_argument("--port", default=8092, type=int, help="本机监听端口")
    parser.add_argument("--journal", default=None,
                        help="本地来件流水文件（不提供则仅保存在内存）")
    args = parser.parse_args()
    with serve("127.0.0.1", args.port, args.journal) as server:
        print(f"业务受理端口 {server.server_address[1]}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
